"""Check the publisher binding without accessing Jenkins or credentials."""
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


class JenkinsCredentialTests(unittest.TestCase):
    def test_release_requires_the_dedicated_folder_credential(self):
        pipeline = (ROOT / 'Jenkinsfile').read_text()
        self.assertEqual(
            re.findall(r"credentialsId:\s*'([^']+)'", pipeline),
            ['zot-ci-war-table'],
        )
        stage = pipeline.split("stage('Build, Scan and Sign')", 1)[1]
        stage = stage.split("stage('Archive Verified Release')", 1)[0]
        self.assertRegex(stage, re.compile(
            r"sh 'bash ci/trusted-main\.sh'\s+"
            r"withCredentials\(\[usernamePassword\(\s+"
            r"credentialsId: 'zot-ci-war-table',\s+"
            r"usernameVariable: 'ZOT_USER',\s+"
            r"passwordVariable: 'ZOT_PASS',\s+"
            r"\)\]\) \{\s+sh 'python3 ci/release\.py'\s+\}",
        ))


if __name__ == '__main__':
    unittest.main()
