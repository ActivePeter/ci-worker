"""An idle repository must not fail polling before callers can poll its default branch."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

POLL = Path(__file__).parent / 'poll.sh'


class PollTests(unittest.TestCase):
    def test_no_open_prs_or_protected_branches_is_success(self):
        with tempfile.TemporaryDirectory() as directory:
            curl = Path(directory) / 'curl'
            curl.write_text("#!/bin/sh\nprintf '[]\\n'\n")
            curl.chmod(0o755)
            env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'], GIE_GIT_TOKEN='test-token')
            result = subprocess.run(['bash', str(POLL.resolve()), 'example/idle', 'test/context', 'run-test'],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('dispatched=0', result.stdout)

    def test_bad_target_branches_do_not_prevent_polling_the_next_target(self):
        with tempfile.TemporaryDirectory() as directory:
            curl = Path(directory) / 'curl'
            curl.write_text("""#!/bin/sh
for arg; do
    case "$arg" in
        */branches/missing|*base=bad-pr*) exit 22 ;;
        */branches/bad-pr) echo '{"name":"bad-pr","commit":{"sha":"retained"}}'; exit ;;
        */branches/healthy) echo '{"name":"healthy","commit":{"sha":"valid"}}'; exit ;;
        *base=healthy*) echo '[]'; exit ;;
        */commits/retained/status|*/commits/valid/status) echo '{"statuses":[]}'; exit ;;
    esac
done
""")
            curl.chmod(0o755)
            env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'], GIE_GIT_TOKEN='test-token')
            result = subprocess.run(
                ['bash', str(POLL.resolve()), 'example/target', 'test/context', 'run-test',
                 '', 'missing,bad-pr,healthy'], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('missing (head lookup failed)', result.stderr)
            self.assertIn('bad-pr (PR lookup failed)', result.stderr)
            self.assertIn('queue valid branch-healthy', result.stdout)
            self.assertIn('queue retained branch-bad-pr', result.stdout)
            self.assertIn('dispatched=2', result.stdout)

    def test_max_dispatches_caps_burst_per_poll(self):
        with tempfile.TemporaryDirectory() as directory:
            curl = Path(directory) / 'curl'
            curl.write_text("""#!/bin/sh
for arg; do
    case "$arg" in
        */branches/b1) echo '{"name":"b1","commit":{"sha":"sha1"}}'; exit ;;
        */branches/b2) echo '{"name":"b2","commit":{"sha":"sha2"}}'; exit ;;
        *base=b1*|*base=b2*) echo '[]'; exit ;;
        */commits/*/status) echo '{"statuses":[]}'; exit ;;
    esac
done
""")
            curl.chmod(0o755)
            env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'],
                       GIE_GIT_TOKEN='test-token', MAX_DISPATCHES='1')
            result = subprocess.run(
                ['bash', str(POLL.resolve()), 'example/target', 'test/context', 'run-test',
                 '', 'b1,b2'], env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('reached MAX_DISPATCHES=1', result.stdout)
            self.assertIn('dispatched=1', result.stdout)


if __name__ == '__main__':
    unittest.main()
