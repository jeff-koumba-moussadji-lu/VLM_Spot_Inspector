import json
import tempfile
import unittest
from pathlib import Path

from mission_inspection.binding_review import review
from mission_inspection.store import Store
from mission_inspection.worker import resolve_element


class BindingReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        work = Path(self.temp.name)
        self.root = work / 'spool'
        self.target = work / 'bindings.json'
        self.old = b'{ "note":"retain me", "bindings": [] }\n'
        self.target.write_bytes(self.old)
        cfgdir = work / 'config'
        cfgdir.mkdir()
        (cfgdir / 'assets.json').write_text(json.dumps({'assets': [
            {'element_id': 'motor', 'asset_id': 'M1', 'profile_id': 'display'},
            {'element_id': 'pump', 'asset_id': 'P1', 'profile_id': 'dial'}]}))
        (cfgdir / 'profiles.json').write_text(json.dumps({
            'display': {'reader': 'ocr', 'unit': 'kW'}, 'dial': {'reader': 'dial', 'unit': 'psi'}}))
        self.cfg = {'legacy_root': str(work), 'bindings': str(self.target)}
        self.output = []

    def enqueue(self, name, group='group1', site=None, mode='live', channel='pose/image'):
        store = Store(self.root, disk_reserve=0)
        m = {'provenance': 'live_orbit' if site else 'live_daq_store',
             'action_name': 'inspection', 'channel': channel}
        if site:
            m['orbit_site_element_uuid'] = site
        else:
            m['group_name'] = group
        ident, _ = store.enqueue(name, b'\xff\xd8\xff' + name.encode(), m, mode=mode)
        return ident, m

    def run_review(self, *answers, list_only=False):
        answers = iter(answers)
        def ask(prompt):
            try:
                return next(answers)
            except StopIteration:
                self.fail('Unexpected prompt: ' + prompt)
        result = review(self.cfg, self.root, list_only, ask, self.output.append)
        self.assertEqual(list(answers), [])
        return result

    def unchanged(self):
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertEqual(list(self.target.parent.glob('bindings.json.*')), [])

    def test_no_live_observations_does_not_create_spool_or_touch_files(self):
        self.assertEqual(self.run_review(), 0)
        self.assertFalse(self.root.exists())
        self.enqueue('rep', mode='replay')
        self.enqueue('derived', channel='project-gauge-ai/reading')
        self.assertEqual(self.run_review(), 0)
        self.unchanged()

    def test_list_skip_and_cancel_are_read_only(self):
        ident, _ = self.enqueue('original')
        self.assertEqual(self.run_review(list_only=True), 0)
        self.assertEqual(self.run_review(''), 0)
        self.assertEqual(self.run_review('motor', '', 'Alex', ''), 0)
        self.unchanged()
        output = '\n'.join(self.output)
        for text in (ident + '.jpg', '/image/' + ident, 'M1', 'display', 'kW'):
            self.assertIn(text, output)

    def test_same_action_distinct_groups_bind_to_different_elements_and_preserve_config(self):
        _, a = self.enqueue('first')
        _, b = self.enqueue('second', group='group2')
        self.assertEqual(self.run_review('pump', '', 'Alex', 'motor', '', 'SAVE'), 2)
        mapping = json.loads(self.target.read_text())
        self.assertEqual(mapping['note'], 'retain me')
        self.assertEqual(next(self.target.parent.glob('bindings.json.bak-*')).read_bytes(), self.old)
        for meta, expected in ((a, 'motor'), (b, 'pump')):
            self.assertEqual(resolve_element({'mode':'live','metadata':meta}, mapping), expected)
        self.assertEqual(self.run_review(), 0)
        self.assertEqual(len(list(self.target.parent.glob('bindings.json.bak-*'))), 1)

    def test_global_scope_cannot_shadow_existing_scoped_binding(self):
        self.enqueue('old')
        self.run_review('motor', '', 'Alex', 'SAVE')
        before = self.target.read_bytes()
        self.enqueue('new', group='group2')
        self.assertEqual(self.run_review('pump', 'UNIQUE'), 0)
        self.assertEqual(before, self.target.read_bytes())
        self.assertEqual(len(list(self.target.parent.glob('bindings.json.bak-*'))), 1)

    def test_missing_scope_or_operator_does_not_bind(self):
        self.enqueue('missing-group', group='')
        self.assertEqual(self.run_review('motor', ''), 0)
        self.assertEqual(self.run_review('motor', 'UNIQUE', ''), 0)
        self.unchanged()
        self.assertEqual(self.run_review('motor', 'UNIQUE', 'Alex', 'SAVE'), 1)
        binding = json.loads(self.target.read_text())['bindings'][0]
        self.assertIs(binding['globally_unique_action'], True)
        self.assertEqual(binding['approved_by'], 'Alex')

    def test_stable_site_ids_disambiguate_same_named_actions(self):
        _, a = self.enqueue('site1', site='site1')
        _, b = self.enqueue('site2', site='site2')
        self.assertEqual(self.run_review('motor', 'Operator', 'pump', 'SAVE'), 2)
        mapping = json.loads(self.target.read_text())
        for meta, expected in ((a,'pump'), (b,'motor')):
            meta['action_name'] = 'renamed'
            self.assertEqual(resolve_element({'mode':'live','metadata':meta}, mapping), expected)

    def test_refuses_stale_review_after_concurrent_update(self):
        self.enqueue('original')
        answers = iter(['motor', '', 'Alex', 'SAVE'])
        replacement = b'{"bindings":[], "changed":true}\n'
        def ask(prompt):
            answer = next(answers)
            if answer == 'SAVE':
                self.target.write_bytes(replacement)
            return answer
        with self.assertRaisesRegex(RuntimeError, 'changed during review'):
            review(self.cfg, self.root, ask=ask, emit=self.output.append)
        self.assertEqual(self.target.read_bytes(), replacement)
        self.assertFalse(list(self.target.parent.glob('bindings.json.bak-*')))
