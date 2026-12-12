#!/usr/bin/env python3
"""Publish verified OCI artifacts. Environment configuration belongs to platform-state."""
import base64
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import shutil
import ssl
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

SOURCE = 'https://github.com/ElijahGartin/the-great-reroll'
DIGEST = re.compile(r'^sha256:[0-9a-f]{64}$')
MEDIA = 'application/vnd.oci.image.index.v1+json'
ACCEPT = ', '.join([MEDIA, 'application/vnd.docker.distribution.manifest.list.v2+json',
                    'application/vnd.oci.image.manifest.v1+json', 'application/vnd.docker.distribution.manifest.v2+json'])
# Every env switch that makes this script or a pinned tool use plain HTTP or
# skip registry TLS verification (Trivy 0.71.0, Syft 1.18.1). Cosign, Helm
# push and Buildx take these only as argv flags, which this script never
# passes. Registry access is HTTPS-only (platform-state#199), so presence alone
# is refused, whatever the value: the tools parse values differently, and
# Trivy treats any non-empty TRIVY_NON_SSL, even "false", as insecure.
INSECURE_ENV = ('CI_REGISTRY_INSECURE', 'TRIVY_INSECURE', 'TRIVY_NON_SSL',
                'SYFT_REGISTRY_INSECURE_USE_HTTP', 'SYFT_REGISTRY_INSECURE_SKIP_TLS_VERIFY')


def run(*args, capture=False, env=None):
    return subprocess.run(args, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None, env=env).stdout


def write(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2) + '\n')


def _redact_secrets(text, password=None):
    if not text:
        return text
    if password:
        text = text.replace(password, '***')
    return re.sub(r'Basic [A-Za-z0-9+/=]+', 'Basic ***', str(text))


def resolve_zot_credentials(host):
    """Registry push credentials from Jenkins env or DOCKER_CONFIG auths (platform-state#415)."""
    user = os.environ.get('ZOT_USER')
    password = os.environ.get('ZOT_PASS')
    if user and password:
        return user, password
    docker_config = os.environ.get('DOCKER_CONFIG')
    if not docker_config:
        raise ValueError(
            'Zot registry credentials required for authenticated push: set ZOT_USER and ZOT_PASS '
            '(Jenkins usernamePassword credential zot-ci-war-table) or mount registry auths at '
            'DOCKER_CONFIG/config.json for ' + host)
    config_path = Path(docker_config) / 'config.json'
    if not config_path.is_file():
        raise ValueError(
            'Zot registry credentials required: missing ' + str(config_path) + ' and ZOT_USER/ZOT_PASS unset')
    auths = json.loads(config_path.read_text()).get('auths', {})
    for entry in _docker_config_auth_entries(auths, host):
        if entry.get('auth'):
            decoded = base64.b64decode(entry['auth']).decode('utf-8')
            found_user, _, found_pass = decoded.partition(':')
            if found_user and found_pass:
                return found_user, found_pass
        if entry.get('username') and entry.get('password'):
            return entry['username'], entry['password']
    raise ValueError(
        'Zot registry credentials required: no auths entry for ' + host + ' in ' + str(config_path))


def _docker_config_auth_entries(auths, host):
    """Yield entries for the exact registry authority, allowing HTTP(S) key prefixes."""
    for key in (host, 'http://' + host, 'https://' + host):
        if key in auths:
            yield auths[key]


def basic_auth_header(user, password):
    return 'Basic ' + base64.b64encode(f'{user}:{password}'.encode()).decode('ascii')


def create_registry_docker_config_dir(host, user, password):
    """Ephemeral DOCKER_CONFIG for release registry clients (mode 0700, never logged)."""
    directory = Path(tempfile.mkdtemp(prefix='release-docker-config-'))
    try:
        os.chmod(directory, 0o700)
        config_path = directory / 'config.json'
        with os.fdopen(os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as config:
            # Changing DOCKER_CONFIG also changes Docker CLI plugin discovery.
            # Keep the checksum-pinned Buildx installed by ci/install-tools.py.
            json.dump({'auths': {host: {'auth': basic_auth_header(user, password)[6:]}},
                       'cliPluginsExtraDirs': ['/opt/war-table-ci/bin']}, config)
    except BaseException:
        remove_registry_docker_config_dir(directory)
        raise
    return directory


def remove_registry_docker_config_dir(directory):
    shutil.rmtree(directory)


def unpack_chart(source, destination):
    # Debian's Python 3.11.2 predates tarfile's extraction filters. Chart SBOM
    # input accepts regular files/directories only and never follows links.
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    with tarfile.open(source) as archive:
        for member in archive.getmembers():
            path = PurePosixPath(member.name)
            if path.is_absolute() or '..' in path.parts or not (member.isdir() or member.isfile()):
                raise ValueError('Unsafe chart archive member')
            target = destination.joinpath(*path.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as data, target.open('xb') as output:
                    shutil.copyfileobj(data, output)


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never follow the registry to another origin or scheme.
        raise urllib.error.HTTPError(req.full_url, code, 'registry redirect refused', headers, fp)


class Registry:
    def __init__(self):
        self.host = os.environ.get('REGISTRY', '')
        pattern = r'[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:[0-9]{1,5})?'
        for name in ('REGISTRY', 'CI_REGISTRY'):
            value = os.environ.get(name, '')
            if value == 'null' or not re.fullmatch(pattern, value):
                raise ValueError(f'{name} must be a lowercase DNS hostname with optional port')
        if os.environ['CI_REGISTRY'] != self.host:
            raise ValueError('REGISTRY and CI_REGISTRY must match')
        insecure = [name for name in INSECURE_ENV if name in os.environ]
        if insecure:
            raise ValueError('Registry access is HTTPS-only; remove ' + ', '.join(insecure) + ' from the environment')
        self._user, self._password = resolve_zot_credentials(self.host)
        self._auth = basic_auth_header(self._user, self._password)
        self.base = 'https://' + self.host
        # System trust with hostname checks, no environment proxies, no redirects.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
            RefuseRedirect())

    def manifest(self, repo, ref, data=None):
        headers = {'Accept': ACCEPT, 'Authorization': self._auth}
        if data is not None:
            headers['Content-Type'] = MEDIA
        request = urllib.request.Request(f'{self.base}/v2/{repo}/manifests/{ref}', data=data,
                                         headers=headers, method='PUT' if data is not None else 'GET')
        try:
            response_ctx = self.opener.open(request, timeout=60)
        except urllib.error.HTTPError as error:
            body = _redact_secrets(error.read().decode('utf-8', errors='replace'), self._password)
            raise urllib.error.HTTPError(
                error.url, error.code, _redact_secrets(error.reason, self._password), error.headers,
                io.BytesIO(body.encode())) from None
        with response_ctx as response:
            body = response.read()
            if data is not None:
                expected = 'sha256:' + hashlib.sha256(data).hexdigest()
                published = self.manifest(repo, ref)
                if published[0] != expected:
                    raise ValueError('Published manifest differs from submitted bytes')
                return published
            digest = 'sha256:' + hashlib.sha256(body).hexdigest()
            if response.headers.get('Docker-Content-Digest', digest) != digest:
                raise ValueError('Registry digest does not match manifest bytes')
            if ref.startswith('sha256:') and ref != digest:
                raise ValueError('Registry returned a different digest')
            return digest, body, response.headers['Content-Type'].split(';')[0]

    def require_absent(self, repo, ref):
        try:
            self.manifest(repo, ref)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return
            raise
        raise ValueError(f'Refusing to overwrite existing tag {repo}:{ref}')


def helm_push_chart(registry, chart_package):
    host = registry.host
    # Helm 3.17.3 supports this flag on both commands. Never write publisher
    # credentials to ambient Helm config; cleanup errors must fail the release.
    with tempfile.TemporaryDirectory(prefix='helm-registry-config-') as directory:
        config_path = Path(directory) / 'config.json'
        with os.fdopen(os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as config:
            config.write('{"auths": {}}\n')
        config_args = ['--registry-config', str(config_path)]
        login = ['helm', 'registry', 'login', host, '--username', registry._user,
                 '--password-stdin', *config_args]
        try:
            subprocess.run(login, input=registry._password, text=True, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            subprocess.run(['helm', 'push', chart_package, 'oci://' + host + '/platform/charts',
                            *config_args], text=True, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as error:
            msg = _redact_secrets('\n'.join(filter(None, (error.stderr, error.stdout))), registry._password)
            if msg:
                print(msg, file=sys.stderr)
            raise subprocess.CalledProcessError(error.returncode, error.cmd, output=msg, stderr=msg) from None


def architecture_manifest(body, arch):
    doc = json.loads(body)
    if 'manifests' in doc:
        matches = [m for m in doc['manifests'] if m.get('platform', {}).get('os') == 'linux'
                   and m.get('platform', {}).get('architecture') == arch]
        if len(matches) != 1 or not DIGEST.fullmatch(matches[0]['digest']):
            raise ValueError(f'Expected exactly one linux/{arch} manifest')
        return matches[0]['digest']
    raise ValueError('Build must emit a platform index for architecture verification')


def verify_chart_content(body, package):
    content = Path(package).read_bytes()
    layers = json.loads(body).get('layers', [])
    if len(layers) != 1 or layers[0].get('mediaType') != 'application/vnd.cncf.helm.chart.content.v1.tar+gzip':
        raise ValueError('Chart must contain exactly its packaged content layer')
    if layers[0].get('digest') != 'sha256:' + hashlib.sha256(content).hexdigest() or layers[0].get('size') != len(content):
        raise ValueError('Published chart does not match the locally packaged source')


def provenance(sha, invocation):
    return {
        'buildDefinition': {
            'buildType': SOURCE + '/ci/jenkins/v1',
            'externalParameters': {'source': SOURCE, 'revision': sha},
            'internalParameters': {},
            'resolvedDependencies': [{'uri': 'git+' + SOURCE, 'digest': {'gitCommit': sha}}],
        },
        'runDetails': {'builder': {'id': SOURCE + '/Jenkinsfile'},
                       'metadata': {'invocationId': invocation}},
    }


def verify_statements(output, ref, kind, expected):
    # cosign versions may emit one envelope per line or a JSON envelope array.
    decoder = json.JSONDecoder()
    envelopes = []
    while output.strip():
        value, end = decoder.raw_decode(output.lstrip())
        output = output.lstrip()[end:]
        envelopes.extend(value if isinstance(value, list) else [value])
    predicates = []
    for envelope in envelopes:
        statement = json.loads(base64.b64decode(envelope['payload'], validate=True))
        subjects = statement.get('subject', [])
        digest = ref.rsplit('@sha256:', 1)[1]
        if not any(subject.get('digest', {}).get('sha256') == digest for subject in subjects):
            raise ValueError('Attestation subject does not match released digest')
        if statement.get('predicateType') != kind:
            raise ValueError('Unexpected attestation predicate type')
        predicates.append(statement.get('predicate'))
    if not all(item in predicates for item in expected):
        raise ValueError('Verified attestations do not contain this build evidence')


def sign_and_verify(ref, sbom_paths, predicate, signing_env):
    common = ['--yes', '--key', '/signing/cosign.key', '--use-signing-config=false', '--tlog-upload=false']
    run('cosign', 'sign', *common, ref, env=signing_env)
    run('cosign', 'attest', *common, '--type', 'https://slsa.dev/provenance/v1', '--predicate', predicate, ref, env=signing_env)
    for path in sbom_paths:
        run('cosign', 'attest', *common, '--type', 'spdxjson', '--predicate', path, ref, env=signing_env)
    verify = ['--key', 'ci/cosign.pub', '--insecure-ignore-tlog']
    run('cosign', 'verify', *verify, ref, env=signing_env)
    for kind, paths in [('https://slsa.dev/provenance/v1', [predicate]), ('https://spdx.dev/Document', sbom_paths)]:
        output = run('cosign', 'verify-attestation', *verify, '--type', kind, ref, capture=True, env=signing_env)
        verify_statements(output, ref, kind, [json.loads(Path(path).read_text()) for path in paths])


def main():
    # Run even when invoked independently of the Jenkinsfile.
    Path('dist/release.json').unlink(missing_ok=True)
    run('bash', 'ci/trusted-main.sh')
    sha = run('git', 'rev-parse', 'HEAD', capture=True).strip()
    build = os.environ['BUILD_NUMBER']
    tag = f'{sha}-{build}-quarantine'
    version = f'1.0.0-ci.{build}.g{sha[:12]}'
    registry = Registry()
    repo = 'platform/war-table'
    image = registry.host + '/' + repo
    chart_repo = 'platform/charts/war-table'
    registry.require_absent(repo, tag)
    registry.require_absent(chart_repo, version)
    cosign_password = Path('/signing/password').read_text().rstrip('\n')
    if Path('/signing/cosign.pub').read_bytes() != Path('ci/cosign.pub').read_bytes():
        raise ValueError('Mounted signing key does not match the reviewed application trust key')
    for key in ('/signing/cosign.key', '/signing/cosign.pub', '/certs/ca.crt', '/certs/tls.crt', '/certs/tls.key'):
        if not Path(key).is_file():
            raise ValueError(f'Missing delivery prerequisite: {key}')
    docker_config = create_registry_docker_config_dir(registry.host, registry._user, registry._password)
    try:
        registry_env = dict(os.environ, DOCKER_CONFIG=str(docker_config))
        manifests = []
        for arch in ('amd64', 'arm64'):
            arch_tag = tag + '-' + arch
            registry.require_absent(repo, arch_tag)
            tls = 'cacert=/certs/ca.crt,cert=/certs/tls.crt,key=/certs/tls.key,servername=' + os.environ[f'BUILDKIT_{arch.upper()}_NAME']
            builder = 'war-table-' + arch
            run('docker', 'buildx', 'create', '--name', builder, '--driver', 'remote', '--platform', 'linux/' + arch,
                '--driver-opt', tls, os.environ[f'BUILDKIT_{arch.upper()}_ADDR'], env=registry_env)
            output = 'type=registry,push=true'
            metadata = f'dist/build-{arch}.json'
            Path('dist').mkdir(exist_ok=True)
            run('docker', 'buildx', 'build', '--builder', builder, '--platform', 'linux/' + arch,
                '--provenance=mode=max', '--metadata-file', metadata, '--tag', image + ':' + arch_tag, '--output', output, '.', env=registry_env)
            built_digest = json.loads(Path(metadata).read_text())['containerimage.digest']
            if not DIGEST.fullmatch(built_digest):
                raise ValueError('BuildKit did not report an immutable artifact digest')
            _, body, _ = registry.manifest(repo, built_digest)
            digest = architecture_manifest(body, arch)
            digest, body, content_type = registry.manifest(repo, digest)
            manifests.append({'mediaType': content_type, 'digest': digest, 'size': len(body),
                              'platform': {'os': 'linux', 'architecture': arch}})
        index = json.dumps({'schemaVersion': 2, 'mediaType': MEDIA, 'manifests': manifests}, separators=(',', ':')).encode()
        image_digest, _, _ = registry.manifest(repo, tag, index)
        artifacts = []
        image_sboms = []
        Path('dist/security/reports').mkdir(parents=True, exist_ok=True)
        Path('dist/security/sboms').mkdir(parents=True, exist_ok=True)
        for descriptor in manifests:
            arch = descriptor['platform']['architecture']
            ref = image + '@' + descriptor['digest']
            sbom = f'dist/security/sboms/app-{arch}.spdx.json'
            report = f'dist/security/reports/app-{arch}-trivy.json'
            run('trivy', 'image', '--image-src', 'remote', '--platform', 'linux/' + arch,
                '--scanners', 'vuln', '--severity', 'HIGH,CRITICAL', '--exit-code', '1',
                '--format', 'json', '--output', report, ref, env=registry_env)
            run('syft', 'registry:' + ref, '--platform', 'linux/' + arch, '-o', 'spdx-json=' + sbom, env=registry_env)
            artifacts.append({'name': 'app-' + arch, 'image': ref, 'digest': descriptor['digest'],
                              'sbomPath': sbom, 'trivyReportPath': report})
            image_sboms.append(sbom)
        run('helm', 'package', 'deploy/helm/war-table', '--version', version, '--app-version', sha,
            '--destination', 'dist/charts')
        # Scan the exact packaged chart contents, not the mutable source tree.
        unpack_chart(f'dist/charts/war-table-{version}.tgz', 'dist/chart-source')
        chart_sbom = 'dist/security/sboms/chart.spdx.json'
        run('syft', 'dir:dist/chart-source', '-o', 'spdx-json=' + chart_sbom)
        helm_push_chart(registry, f'dist/charts/war-table-{version}.tgz')
        chart_digest, chart_body, _ = registry.manifest(chart_repo, version)
        verify_chart_content(chart_body, f'dist/charts/war-table-{version}.tgz')
        chart_ref = registry.host + '/' + chart_repo + '@' + chart_digest
        artifacts.append({'name': 'chart', 'image': chart_ref, 'digest': chart_digest, 'sbomPath': chart_sbom})
        manifest = {'version': '1', 'generatedAt': datetime.now(timezone.utc).isoformat(),
                    'sourceSHA': sha, 'imageIndexDigest': image_digest, 'artifacts': artifacts}
        write('dist/security/sbom-manifest.json', manifest)
        run('python3', 'scripts/validate_sbom_manifest.py', '--manifest', 'dist/security/sbom-manifest.json',
            '--repo-root', '.', '--require-digest')
        predicate = 'dist/security/provenance.json'
        write(predicate, provenance(sha, os.environ.get('BUILD_TAG', 'war-table-' + build)))
        signing_env = dict(registry_env, COSIGN_PASSWORD=cosign_password)
        sign_and_verify(image + '@' + image_digest, image_sboms, predicate, signing_env)
        sign_and_verify(chart_ref, [chart_sbom], predicate, signing_env)
    finally:
        remove_registry_docker_config_dir(docker_config)
    # The only promotion input is written after verification AND credential cleanup.
    write('dist/release.json', {'application': 'war-table', 'chartVersion': version,
          'imageDigest': image_digest, 'chartDigest': chart_digest, 'sourceSHA': sha,
          'sbomManifestSHA256': hashlib.sha256(Path('dist/security/sbom-manifest.json').read_bytes()).hexdigest()})


if __name__ == '__main__':
    main()
