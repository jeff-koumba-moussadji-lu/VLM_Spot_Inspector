"""1.6.1: installing the same version again keeps the version ROLLBACK goes back to (service/coreio.sh keep_previous)."""
import pathlib
import subprocess
import tempfile
import unittest

COREIO = pathlib.Path(__file__).resolve().parents[1] / 'service' / 'coreio.sh'


def run_keep_previous(home, incoming):
    script = (
        'source <(sed \'/^case "${1:-}" in/,$d\' "$1")\n'
        'HOME_DIR="$2"; APP="$HOME_DIR/app"\n'
        'keep_previous "$3"\n'
        'mv "$3" "$APP"\n'
    )
    out = subprocess.run(['bash', '-c', script, 'x', str(COREIO), str(home), str(incoming)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    assert out.returncode == 0, out.stdout
    return out.stdout


def make(folder, version):
    folder.mkdir(parents=True)
    (folder / 'VERSION').write_text(version + '\n')


def version(folder):
    return (folder / 'VERSION').read_text().strip() if (folder / 'VERSION').exists() else None


class KeepPrevious161(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name) / 'gauge-ai'
        self.home.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def install(self, new):
        incoming = self.home / 'incoming' / 'app'
        make(incoming, new)
        return run_keep_previous(self.home, incoming)

    def test_upgrade_from_pilot_keeps_142(self):
        make(self.home / 'app', '1.4.2')
        out = self.install('1.6.1')
        self.assertEqual(version(self.home / 'app'), '1.6.1')
        self.assertEqual(version(self.home / 'previous'), '1.4.2')
        self.assertIn('Previous version 1.4.2 kept', out)

    def test_second_run_of_same_version_keeps_142(self):
        make(self.home / 'app', '1.4.2')
        self.install('1.6.1')
        out = self.install('1.6.1')          # a rerun, e.g. after the first run stopped at the libraries step
        self.assertEqual(version(self.home / 'app'), '1.6.1')
        self.assertEqual(version(self.home / 'previous'), '1.4.2')
        self.assertIn('ROLLBACK still goes back to 1.4.2', out)

    def test_same_version_without_previous_keeps_a_copy(self):
        make(self.home / 'app', '1.6.1')     # new robot, second run: nothing older exists
        self.install('1.6.1')
        self.assertEqual(version(self.home / 'previous'), '1.6.1')

    def test_next_upgrade_keeps_the_running_version(self):
        make(self.home / 'app', '1.6.1')
        make(self.home / 'previous', '1.4.2')
        self.install('1.7.0')
        self.assertEqual(version(self.home / 'app'), '1.7.0')
        self.assertEqual(version(self.home / 'previous'), '1.6.1')

    def test_unfinished_copy_never_replaces_142(self):
        (self.home / 'app').mkdir()          # installed copy without VERSION (an install cut short)
        make(self.home / 'previous', '1.4.2')
        out = self.install('1.6.1')
        self.assertEqual(version(self.home / 'app'), '1.6.1')
        self.assertEqual(version(self.home / 'previous'), '1.4.2')
        self.assertIn('has no version', out)

    def test_first_install_keeps_nothing(self):
        out = self.install('1.6.1')
        self.assertEqual(version(self.home / 'app'), '1.6.1')
        self.assertFalse((self.home / 'previous').exists())
        self.assertEqual(out.strip(), '')


if __name__ == '__main__':
    unittest.main()
