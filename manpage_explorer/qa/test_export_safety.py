"""0.0.5 export regression tests; no Qt or native man required."""
import ast
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from manpage_explorer import export_engine as e


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ExportFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manual = self.root / 'man' / 'man1' / 'example.1'
        self.old_manual = self.root / 'oldman' / 'man1' / 'old.1'
        self.alias_target = self.root / 'other' / 'alias.1'
        self.cache = self.root / 'cache' / 'search.sqlite3'
        self.settings = self.root / 'config' / 'prefs.conf'
        self.app_file = self.root / 'app' / 'applet.py'
        self.out = self.root / 'output'
        self.out.mkdir()
        for path in (self.manual, self.old_manual, self.alias_target, self.settings, self.app_file):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('protected: ' + path.name)
        self.cache.parent.mkdir()
        self.path_patch = patch.object(e, 'configured_manual_paths', return_value=[self.manual.parents[1]])
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)

    def guard(self):
        return e.build_protection(self.cache, self.settings, self.app_file.parent)

    def write(self, dest, text='exported'):
        return e.atomic_export(dest, text, self.guard)

    def make_index(self):
        with closing(sqlite3.connect(self.cache)) as db, db:
            db.executescript('CREATE TABLE sources(path TEXT); CREATE TABLE documents(path TEXT, target TEXT);')
            db.execute('INSERT INTO sources VALUES (?)', (str(self.old_manual.parents[1]),))
            db.execute('INSERT INTO documents VALUES (?,?)', (str(self.old_manual), str(self.alias_target)))

    def assert_blocked(self, path):
        before = digest(path) if path.is_file() else None
        with self.assertRaises(e.ExportError):
            self.write(path)
        if before is not None:
            self.assertEqual(digest(path), before)
        self.assertFalse(list(self.root.rglob('.manpage-export-*.tmp')))



class ExportSafety(ExportFixture):
    def test_new_export(self):
        path = self.out / 'report.txt'
        self.assertEqual(self.write(path, 'UTF-8: café\n'), path)
        self.assertEqual(path.read_bytes(), 'UTF-8: café\n'.encode())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.out.glob('.*.tmp')))

    def test_normal_overwrite(self):
        p = self.out / 'old.txt'; p.write_text('old')
        self.write(p)
        self.assertEqual(p.read_text(), 'exported')

    def test_before_first_scan(self):
        self.assertFalse(self.cache.exists())
        self.assert_blocked(self.manual)
        self.assert_blocked(self.manual.parent / 'new.txt')
        self.assertFalse((self.manual.parent / 'new.txt').exists())

    def test_cached_sources_and_alias(self):
        self.make_index()
        self.assert_blocked(self.old_manual)
        self.assert_blocked(self.old_manual.parent / 'new.txt')
        self.assert_blocked(self.alias_target)
        self.assert_blocked(self.cache)

    def test_symlink_destination(self):
        p = self.out / 'link'; p.symlink_to(self.manual)
        self.assert_blocked(p)
        self.assertTrue(p.is_symlink())

    def test_symlink_parent(self):
        p = self.out / 'link'; p.symlink_to(self.manual.parent, target_is_directory=True)
        self.assert_blocked(p / self.manual.name)
        self.assert_blocked(p / 'new.txt')

    def test_external_symlink_source_before_scan(self):
        (self.manual.parent / 'alias.1').symlink_to(self.alias_target)
        self.assert_blocked(self.alias_target)

    def test_external_symlink_directory(self):
        (self.manual.parent / 'external').symlink_to(self.alias_target.parent, target_is_directory=True)
        self.assert_blocked(self.alias_target)
        self.assert_blocked(self.alias_target.parent / 'new.txt')

    def test_hardlink(self):
        p = self.out / 'linked.txt'; os.link(self.manual, p)
        self.assert_blocked(p)
        self.assertEqual(digest(p), digest(self.manual))
        self.assertEqual(p.stat().st_ino, self.manual.stat().st_ino)

    def test_app_data(self):
        self.make_index()
        for p in (self.cache, self.settings, self.app_file,
                  self.cache.parent / 'search.sqlite3-wal',
                  self.cache.parent / 'search.sqlite3-shm',
                  self.cache.parent / 'scan.lock', self.settings.parent / 'new.conf',
                  self.app_file.parent / 'new.py'):
            with self.subTest(path=p): self.assert_blocked(p)

    def test_application_symlink_target(self):
        (self.cache.parent / 'alias').symlink_to(self.alias_target)
        self.assert_blocked(self.alias_target)

    def test_missing_configured_path(self):
        root = self.root / 'missing'
        with patch.object(e, 'configured_manual_paths', return_value=[root]):
            g = self.guard()
            with self.assertRaises(e.ExportError): g.check(root / 'new.txt')

    def test_corrupt_index_fails_closed(self):
        self.cache.write_text('not a database')
        self.assert_blocked(self.out / 'new.txt')

    def test_missing_index_with_in_memory_records(self):
        with self.assertRaises(e.ExportError):
            e.build_protection(self.cache, self.settings, self.app_file.parent, [{'path': str(self.old_manual)}])

    def test_path_discovery_failure(self):
        with patch.object(e, 'configured_manual_paths', side_effect=e.ExportError('unknown paths')):
            self.assert_blocked(self.out / 'new.txt')

    def test_inaccessible_source_fails_closed(self):
        with patch.object(e.os, 'scandir', side_effect=PermissionError('denied')):
            with self.assertRaises(e.ExportError): self.write(self.out / 'new.txt')

    def test_nonregular_destinations(self):
        fifo = self.out / 'fifo'; os.mkfifo(fifo)
        for p in (self.out, fifo):
            with self.assertRaises(e.ExportError): self.write(p)
        self.assertTrue(fifo.exists())

    def test_failed_write(self):
        p = self.out / 'old.txt'; p.write_text('old')
        def fail(fd, text):
            os.write(fd, b'partial'); raise OSError('disk full')
        with patch.object(e, '_write_payload', side_effect=fail): self.assert_blocked(p)

    def test_failed_replace(self):
        p = self.out / 'old.txt'; p.write_text('old')
        with patch.object(e.os, 'replace', side_effect=OSError('replacement failure')): self.assert_blocked(p)

    def test_failed_new_commit(self):
        p = self.out / 'new.txt'
        with patch.object(e.os, 'link', side_effect=OSError('commit failure')): self.assert_blocked(p)
        self.assertFalse(p.exists())

    def test_destination_identity_change(self):
        p = self.out / 'old.txt'; p.write_text('old')
        original_write = e._write_payload
        def change(fd, text):
            original_write(fd, text)
            p.unlink(); p.write_text('replacement')
        with patch.object(e, '_write_payload', side_effect=change):
            with self.assertRaises(e.ExportError): self.write(p)
        self.assertEqual(p.read_text(), 'replacement')
        self.assertFalse(list(self.out.glob('.*.tmp')))

    def test_destination_appears(self):
        p = self.out / 'new.txt'
        original_write = e._write_payload
        def change(fd, text):
            original_write(fd, text); p.write_text('other writer')
        with patch.object(e, '_write_payload', side_effect=change):
            with self.assertRaises(e.ExportError): self.write(p)
        self.assertEqual(p.read_text(), 'other writer')

    def test_concurrent_new_file_at_commit(self):
        p = self.out / 'new.txt'
        original_link = e.os.link
        def race(*args, **kwargs):
            p.write_text('concurrent file')
            return original_link(*args, **kwargs)
        with patch.object(e.os, 'link', side_effect=race):
            with self.assertRaises(e.ExportError): self.write(p)
        self.assertEqual(p.read_text(), 'concurrent file')
        self.assertFalse(list(self.out.glob('.*.tmp')))

    def test_parent_rename(self):
        p = self.out / 'new.txt'
        renamed = self.root / 'renamed'
        original_write = e._write_payload
        def change(fd, text):
            original_write(fd, text); self.out.rename(renamed); self.out.mkdir()
        with patch.object(e, '_write_payload', side_effect=change):
            with self.assertRaises(e.ExportError): self.write(p)
        self.assertFalse(p.exists()); self.assertFalse(list(renamed.iterdir()))

    def test_protection_changes_during_write(self):
        p = self.out / 'new.txt'
        old, new = self.guard(), self.guard()
        new.add(self.out, manual=True)
        with self.assertRaises(e.ExportError):
            e.atomic_export(p, 'exported', iter([old, new]).__next__)
        self.assertFalse(p.exists()); self.assertFalse(list(self.out.iterdir()))

    def test_relative_path(self):
        p = self.out / 'relative.txt'
        cwd = Path.cwd()
        try:
            os.chdir(self.out); self.write('relative.txt')
        finally: os.chdir(cwd)
        self.assertEqual(p.read_text(), 'exported')

    def test_configured_roots_union(self):
        self.path_patch.stop()
        with patch.dict(os.environ, {'MANPATH': '/custom/man:/missing/man:'}), patch.object(e.shutil, 'which', return_value='/bin/manpath'), patch.object(e.subprocess, 'run', return_value=SimpleNamespace(stdout='/native/man\n')):
            roots = e.configured_manual_paths()
            for name in (*e.DEFAULT_MANUAL_PATHS, '/custom/man', '/missing/man', '/native/man'):
                self.assertIn(Path(name), roots)

    def test_failed_manpath_does_not_fallback_silently(self):
        self.path_patch.stop()
        with patch.object(e.shutil, 'which', return_value='/bin/manpath'), patch.object(e.subprocess, 'run', side_effect=OSError('failed')):
            with self.assertRaises(e.ExportError): e.configured_manual_paths()


class ExportIntegration(ExportFixture):
    # Execute only the actual export methods and authoritative formatters,
    # substituting the dialog boundary rather than simulating the writer.
    def setUp(self):
        super().setUp()
        package = Path(__file__).resolve().parents[1]
        support = ast.parse((package / '_support.py').read_text())
        names = {'_safe_scalar', '_friendly_label', '_export_schema', '_slug', '_plain_text_export', '_csv_export', '_markdown_export'}
        ns = dict(Path=Path, os=os, json=json, re=re, csv=csv, io=io,
                  atomic_export=e.atomic_export, build_protection=e.build_protection,
                  ExportError=e.ExportError, APPLET_NAME='Manpage Explorer')
        exec(compile(ast.Module(body=[node for node in support.body if isinstance(node, ast.FunctionDef) and node.name in names], type_ignores=[]), '<support formatters>', 'exec'), ns)
        tree = ast.parse((package / 'applet.py').read_text())
        tab = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'ManpageTab')
        methods = {'_export_protection', '_write_export', 'export_current_data', 'export_catalogue', 'export_manual'}
        ns['__file__'] = str(self.app_file.parent / 'manpage_explorer' / 'applet.py')
        ns['QFileDialog'] = SimpleNamespace(getSaveFileName=lambda *args: self.dialog)
        ns['QMessageBox'] = SimpleNamespace(critical=lambda *a: self.errors.append(a[-1]), information=lambda *a: self.errors.append(a[-1]), question=lambda *a: self.confirm, StandardButton=SimpleNamespace(Yes=1, No=2))
        exec(compile(ast.Module(body=[node for node in tab.body if isinstance(node, ast.FunctionDef) and node.name in methods], type_ignores=[]), '<applet export methods>', 'exec'), ns)
        self.errors = []; self.status = []; self.confirm = 1
        self.owner = type('Owner', (), {name: ns[name] for name in methods})()
        self.owner.index = self.cache
        self.owner.settings = SimpleNamespace(fileName=lambda: str(self.settings))
        self.owner.records = []
        self.owner.set_status = self.status.append
        self.owner.visible_records = [{'name':'example','section':'1','description':'demo','path':str(self.manual),'id':'internal'}]
        self.owner.columns = [('name','Manpage'),('section','Section'),('description','Description'),('path','Source Path')]
        self.owner.page_text = 'Rendered manual\n'
        self.owner.current_record = lambda: dict(self.owner.visible_records[0], availability='Available')
        self.owner.reader_title = SimpleNamespace(text=lambda:str(self.manual))

    def test_all_catalogue_formats(self):
        for ext, fmt in [('txt','Plain Text'),('csv','CSV'),('json','JSON'),('md','Markdown')]:
            p = self.out / ('report.' + ext)
            self.dialog = (str(p), fmt)
            self.owner.export_catalogue(columns=self.owner.columns[:2])
            text = p.read_text()
            self.assertIn('example', text)
            self.assertNotIn('internal', text)
            self.assertNotIn(str(self.manual), text)
            self.assertFalse(self.errors)
        self.assertEqual(json.loads((self.out / 'report.json').read_text())['items'], [{'name':'example','section':'1'}])

    def test_manual_export(self):
        p = self.out / 'manual.txt'; self.dialog = (str(p), 'Plain Text')
        with patch.object(self.owner.export_manual.__func__.__globals__['QFileDialog'],'getSaveFileName',return_value=self.dialog) as dialog:
            self.owner.export_manual()
        self.assertEqual(dialog.call_args.args[2],'example(1).txt')
        self.assertEqual(p.read_text(), self.owner.page_text)

    def test_both_workflows_block_protected_files(self):
        self.make_index()
        for p in (self.manual, self.cache, self.settings, self.alias_target):
            before = digest(p); self.dialog = (str(p), 'Plain Text')
            self.owner.export_catalogue(); self.owner.export_manual(); self.owner.export_current_data()
            self.assertEqual(digest(p), before)
        self.assertEqual(len(self.errors), 12)

    def test_suffix_overwrite_confirmation(self):
        p = self.out / 'report.txt'; p.write_text('old')
        self.dialog = (str(p.with_suffix('')), 'Plain Text')
        self.confirm = 2; self.owner.export_catalogue(); self.assertEqual(p.read_text(), 'old')
        self.confirm = 1; self.owner.export_catalogue(); self.assertIn('example', p.read_text())

    def test_cancel_dialog(self):
        self.dialog = ('', '')
        self.owner.export_catalogue(); self.owner.export_manual()
        self.assertFalse(list(self.out.iterdir()))


if __name__ == '__main__':
    unittest.main(verbosity=2)
