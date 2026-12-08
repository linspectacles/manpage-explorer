import sys, tempfile, threading, unittest, gzip, bz2, lzma, sqlite3, ast, hashlib
from contextlib import closing
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from manpage_explorer import search_engine as e
from manpage_explorer.discovery_engine import discover
from manpage_explorer.library_engine import Stopped, LibraryError, normalise_rendered_text
class Backend(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'man'; self.root.mkdir(); self.db=Path(self.tmp.name)/'cache'/'search.sqlite3'; self.stop=threading.Event()
        for sec in ['1','2','8','3p']: (self.root/f'man{sec}').mkdir()
        self.add('mount','8','Mount a filesystem','mount namespaces and --recursive')
        self.add('mount','2','Mount a filesystem','system call')
        self.add('other','1','Utility','memory allocation and mount')
        self.add('alloc','3p','Memory allocation','allocate memory')
    def tearDown(self): self.tmp.cleanup()
    def add(self,name,sec,desc,body):
        p=self.root/f'man{sec}'/f'{name}.{sec}'; p.write_text(f'NAME\n    {name} - {desc}\n\nDESCRIPTION\n    {body}\n'); return p
    @staticmethod
    def render(path,root,stop): return path.read_text()
    def scan(self,renderer=None):return e.scan(self.db,self.stop,roots=[self.root],renderer=renderer or self.render)
    def test_scan_search(self):
        r=self.scan(); self.assertEqual(r['total'],4); self.assertTrue(e.valid(self.db)); self.assertEqual([x['name'] for x in e.catalogue(self.db,'mount')][:2],['mount','mount']); self.assertEqual(e.catalogue(self.db,'mount(8)')[0]['section'],'8'); self.assertEqual(e.catalogue(self.db,'8 mount')[0]['section'],'8'); self.assertEqual(e.catalogue(self.db,'--recursive')[0]['section'],'8'); self.assertEqual(e.catalogue(self.db,'memory allocation')[0]['name'],'alloc'); self.assertEqual(len(e.catalogue(self.db,'','3p')),1); self.assertIn('system call',e.read_page(self.db,e.catalogue(self.db,'mount(2)')[0]['id']))
    def test_incremental(self):
        self.scan(); self.assertEqual(self.scan()['reused'],4); (self.root/'man2/mount.2').unlink(); self.add('new','1','New','fresh'); r=self.scan(); self.assertEqual(r['reused'],3); self.assertEqual(r['total'],4); self.assertEqual(e.catalogue(self.db,'mount(2)'),[])
    def test_cancel_preserves(self):
        self.scan(); before=self.db.read_bytes(); self.add('new','1','New','fresh'); self.stop.set(); self.assertRaises(Stopped,self.scan); self.assertEqual(before,self.db.read_bytes())
    def test_midscan_cancel(self):
        self.scan(); before=self.db.read_bytes(); self.add('new','1','New','fresh')
        def stop(*args): self.stop.set(); raise Stopped('stop')
        self.assertRaises(Stopped,self.scan,stop); self.assertEqual(before,self.db.read_bytes()); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3')))
    def test_aliases(self):
        p=self.root/'man8/alias.8'; p.write_text('.so man8/mount.8\n'); (self.root/'man8/link.8').symlink_to('mount.8'); (self.root/'man8/bad.8').write_text('.so man8/absent.8\n'); (self.root/'man8/cycle.8').write_text('.so man8/cycle.8\n'); rows,warnings=discover([self.root],self.stop); self.assertEqual(len(warnings),2); self.assertEqual([x['target'] for x in rows if x['name']=='alias'],[str(self.root/'man8/mount.8')]); self.assertEqual(len(rows),8); self.assertEqual({x['name'] for x in rows if x['error']},{'bad','cycle'})
    def test_compression_discovery(self):
        for i,opener,ext in [(1,gzip.open,'.gz'),(2,bz2.open,'.bz2'),(3,lzma.open,'.xz')]:
            with opener(self.root/f'man1/compressed{i}.1{ext}','wb') as f:f.write(b'.TH TEST 1\n')
        self.assertEqual(len(discover([self.root],self.stop)[0]),7)
    def test_render_failure(self):
        def fail(*args):raise LibraryError('formatter failure')
        self.assertRaises(LibraryError,self.scan,fail); self.assertFalse(self.db.exists())
    def test_normalisation(self):self.assertEqual(normalise_rendered_text('\nN\bNAME\n  a  \n'),'NAME\n  a\n')
    def test_no_fts_fallback(self):
        self.scan()
        with closing(sqlite3.connect(self.db)) as db, db:
            try:db.execute('DROP TABLE manual_fts')
            except sqlite3.OperationalError:pass
        self.assertEqual(e.validation(self.db)['state'],'Damaged')
        self.assertTrue(e.catalogue(self.db,'system call'))
    def test_cancel_lock(self):
        import fcntl
        self.db.parent.mkdir();
        with open(self.db.parent/'scan.lock','a+b') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB); self.assertRaises(LibraryError,self.scan)


# 0.0.6: acquisition preservation, source failures and persistent diagnostics.
import os, shutil, subprocess
from unittest.mock import patch
from manpage_explorer import discovery_engine as d, export_engine as x

class Acquisition(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base/'man'; self.root.mkdir()
        self.other = self.base/'other'; self.other.mkdir()
        self.db = self.base/'cache'/'search.sqlite3'
        self.stop = threading.Event()
        self.a = self.add('a', body='original searchable aardvark')
        self.b = self.add('b', section='8', body='independent readable manual')

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, name, section='1', body='content', root=None):
        root = root or self.root
        folder = root / ('man'+section); folder.mkdir(exist_ok=True)
        path = folder / (name+'.'+section)
        path.write_text(f'NAME\n    {name} - Example\n\nDESCRIPTION\n    {body}\n')
        return path

    @staticmethod
    def renderer(path, root, stop):
        return path.read_text()

    def scan(self, roots=None, renderer=None, progress=lambda *args:None):
        return e.scan(self.db,self.stop,progress,roots=[self.root] if roots is None else roots,renderer=renderer or self.renderer)

    def row(self, name):
        return next(r for r in e.catalogue(self.db) if r['name']==name)

    def stored(self, name):
        with e.connect(self.db) as conn:
            return dict(conn.execute('SELECT * FROM documents WHERE name=?',(name,)).fetchone())

    def partial_renderer(self, path, root, stop):
        if path == self.a:
            raise LibraryError('transient formatter failure')
        return self.renderer(path,root,stop)

    def test_changed_manual_preserved_and_retried(self):
        self.scan(); old=self.stored('a'); self.a.write_text('new text after change')
        r=self.scan(renderer=self.partial_renderer); retained=self.stored('a')
        self.assertEqual((r['readable'],r['retained'],r['unavailable'],r['total']),(2,1,0,2))
        for key in ('id','body','signature','target','description'):
            self.assertEqual(old[key],retained[key])
        self.assertIn('transient formatter failure',retained['error'])
        self.assertEqual(self.row('a')['availability'],'Retained')
        self.assertIn('aardvark',e.read_page(self.db,old['id']))
        self.assertEqual(e.catalogue(self.db,'aardvark')[0]['id'],old['id'])
        r=self.scan(renderer=self.partial_renderer); self.assertEqual(r['retained'],1)
        r=self.scan(); self.assertEqual(r['updated'],1); self.assertEqual(self.row('a')['availability'],'Available')
        self.assertEqual(e.read_page(self.db,old['id']),'new text after change')
        self.assertNotEqual(self.stored('a')['signature'],old['signature'])

    def test_new_unavailable_and_recovery(self):
        self.scan(); p=self.add('new')
        def renderer(path,root,stop):
            if path==p: raise LibraryError('new failure')
            return self.renderer(path,root,stop)
        r=self.scan(renderer=renderer)
        self.assertEqual((r['total'],r['readable'],r['unavailable']),(3,2,1))
        row=self.row('new'); self.assertEqual(row['availability'],'Unavailable')
        with self.assertRaisesRegex(LibraryError,'new failure'): e.read_page(self.db,row['id'])
        self.assertEqual(self.stored('new')['signature'],'')
        self.scan(); self.assertEqual(self.row('new')['id'],row['id']); self.assertEqual(self.row('new')['availability'],'Available')

    def test_file_unreadable_discovery_retains(self):
        self.scan(); old=self.stored('a')
        actual=d._read_source
        def unreadable(path,stop):
            if path==self.a: raise PermissionError('permission denied fixture')
            return actual(path,stop)
        with patch.object(d,'_read_source',side_effect=unreadable): r=self.scan()
        self.assertEqual(r['retained'],1); self.assertEqual(self.stored('a')['body'],old['body'])
        report,_=e.acquisition_details(self.db)
        self.assertTrue(any(str(self.a) in w and 'permission denied' in w for w in report['warnings']))

    def test_inaccessible_section_retains(self):
        self.scan(); actual=Path.iterdir
        def blocked(path):
            if path==self.a.parent: raise PermissionError('section denied')
            return actual(path)
        with patch.object(Path,'iterdir',blocked): r=self.scan()
        self.assertEqual(r['retained'],1); self.assertEqual(r['removed'],0)
        report,_=e.acquisition_details(self.db)
        self.assertTrue(any(q['path']==str(self.a.parent) and q['state']=='Permission denied' for q in report['directories']))

    def test_inaccessible_root_retains(self):
        self.add('c',root=self.other); self.scan([self.root,self.other]); actual=Path.iterdir
        def blocked(path):
            if path==self.root: raise PermissionError('root denied')
            return actual(path)
        with patch.object(Path,'iterdir',blocked): r=self.scan([self.root,self.other])
        self.assertEqual((r['retained'],r['removed'],r['readable']),(2,0,3))

    def test_missing_explicit_root_retains(self):
        self.add('c',root=self.other); self.scan([self.root,self.other])
        self.root.rename(self.base/'offline')
        r=self.scan([self.root,self.other]); self.assertEqual((r['retained'],r['removed']),(2,0))
        report,_=e.acquisition_details(self.db)
        self.assertTrue(any(q['path']==str(self.root) and q['state']=='Missing' for q in report['directories']))
        self.assertTrue(any(str(self.root) in w for w in report['warnings']))

    def test_scope_change_is_not_deletion(self):
        self.add('c',root=self.other); self.scan([self.root,self.other])
        r=self.scan([self.other]); self.assertEqual((r['retained'],r['removed']),(2,0))
        self.assertIn(str(self.root),e.sources(self.db))
        report,_=e.acquisition_details(self.db)
        self.assertTrue(any(q['path']==str(self.root) and q['state']=='Outside current configured scope' for q in report['directories']))

    def test_manpath_failure_does_not_confirm_removal(self):
        self.scan(); self.a.unlink()
        def fallback(report,stop):
            report['path_failure']='manpath failed: fixture'
            return [self.root]
        before=self.db.read_bytes()
        with patch.object(e,'manual_paths',side_effect=fallback):
            with self.assertRaisesRegex(LibraryError,'Acquisition storage rejected'): e.scan(self.db,self.stop,renderer=self.renderer)
        self.assertEqual(self.db.read_bytes(),before); self.assertIn('aardvark',e.read_page(self.db,self.row('a')['id']))

    def test_actual_manpath_failure_report(self):
        report={}
        with patch.object(d.shutil,'which',return_value='/usr/bin/manpath'), patch.object(d.subprocess,'Popen',side_effect=OSError('fixture failure')), patch.dict(os.environ,{'MANPATH':str(self.root)}):
            self.assertEqual(d.manual_paths(report),[self.root])
        self.assertIn('manpath failed',report['path_failure'])

    def test_removed_file_confirmed(self):
        self.scan(); self.a.unlink(); r=self.scan()
        self.assertEqual(r['removed'],1); self.assertEqual([q['name'] for q in e.catalogue(self.db)],['b'])

    def test_removed_section_confirmed(self):
        self.scan(); shutil.rmtree(self.a.parent); r=self.scan(); self.assertEqual(r['removed'],1)

    def test_all_removed_after_complete_discovery(self):
        self.scan(); self.a.unlink(); self.b.unlink(); r=self.scan(); self.assertEqual((r['total'],r['removed']),(0,2)); self.assertTrue(e.valid(self.db))

    def test_total_failure_preserves_database_and_attempt(self):
        self.scan(); before=self.db.read_bytes(); self.a.write_text('changed'); self.b.write_text('changed')
        def fail(*args): raise LibraryError('complete formatter failure')
        with self.assertRaises(LibraryError): self.scan(renderer=fail)
        self.assertEqual(before,self.db.read_bytes())
        committed,attempt=e.acquisition_details(self.db)
        self.assertEqual(committed['counts']['readable'],2); self.assertEqual(attempt['state'],'Failed')
        self.assertEqual(attempt['counts']['retained'],2); self.assertEqual(len(attempt['outcomes']),2)
        self.scan(); self.assertIsNone(e.acquisition_details(self.db)[1])

    def test_all_roots_missing_preserves_database(self):
        self.scan(); before=self.db.read_bytes(); self.root.rename(self.base/'offline')
        with self.assertRaisesRegex(LibraryError,'No accessible'): self.scan()
        self.assertEqual(before,self.db.read_bytes()); self.assertEqual(e.acquisition_details(self.db)[1]['state'],'Failed')

    def test_cancellation_during_partial_acquisition(self):
        self.scan(); before=self.db.read_bytes(); self.a.write_text('changed'); self.add('z')
        def progress(stage,current,total):
            if current: self.stop.set()
        with self.assertRaises(Stopped): self.scan(renderer=self.partial_renderer,progress=progress)
        self.assertEqual(before,self.db.read_bytes()); self.assertEqual(e.acquisition_details(self.db)[1]['state'],'Cancelled')
        self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3')))

    def test_corrupt_compressed_files_isolated(self):
        self.scan()
        for ext,data in [('.gz',b'\x1f\x8b\x08\0\0\0\0\0\0\xffgarbage'),('.bz2',b'BZh9garbage'),('.xz',b'\xfd7zXZ\0garbage'),('.lzma',b'garbage')]:
            (self.a.parent/('bad'+ext[1:]+'.1'+ext)).write_bytes(data)
        r=self.scan(); self.assertEqual((r['readable'],r['unavailable'],r['warnings']),(2,4,4))
        self.assertTrue(all(q['availability']=='Unavailable' for q in e.catalogue(self.db) if q['name'].startswith('bad')))

    def test_corrupt_existing_compressed_retained(self):
        p=self.a.parent/'zip.1.gz'; p.write_bytes(gzip.compress(b'valid'))
        def render(path,root,stop):
            return gzip.decompress(path.read_bytes()).decode() if path.suffix=='.gz' else self.renderer(path,root,stop)
        self.scan(renderer=render); p.write_bytes(b'broken')
        r=self.scan(renderer=render); self.assertEqual(r['retained'],1); self.assertEqual(e.read_page(self.db,self.row('zip')['id']),'valid')

    def test_decompressed_size_limit(self):
        p=self.a.parent/'large.1.gz'; p.write_bytes(gzip.compress(b'X'*1025))
        with patch.object(d,'LIMIT',1024):
            rows,warnings=d.discover([self.root],self.stop)
        self.assertIn('size limit',next(q['error'] for q in rows if q['name']=='large'))

    def test_missing_external_decompressor(self):
        (self.a.parent/'missing.1.zst').write_bytes(b'not decoded')
        (self.a.parent/'missingz.1.Z').write_bytes(b'not decoded')
        with patch.object(d.shutil,'which',return_value=None):
            r=self.scan()
        self.assertEqual(r['unavailable'],2)
        self.assertIn('No decompressor available',self.row('missing')['error'])

    def test_compressed_aliases_and_chains(self):
        for ext,compressor in [('.gz',gzip.compress),('.bz2',bz2.compress),('.xz',lzma.compress),('.lzma',lambda b:lzma.compress(b,format=lzma.FORMAT_ALONE))]:
            (self.a.parent/('alias'+ext[1:]+'.1'+ext)).write_bytes(compressor(b'.so man1/a.1\n'))
        (self.a.parent/'chain.1').write_text('.so man1/aliasgz.1\n')
        rows,warnings=d.discover([self.root],self.stop); self.assertFalse(warnings)
        for q in rows:
            if q['name'].startswith('alias') or q['name']=='chain': self.assertEqual(q['target'],str(self.a))

    @unittest.skipUnless(shutil.which('zstd'),'zstd unavailable')
    def test_real_zstd_alias(self):
        p=self.a.parent/'zstd.1.zst'
        p.write_bytes(subprocess.run(['zstd','-q','-c'],input=b'.so man1/a.1\n',capture_output=True,check=True).stdout)
        self.assertEqual(d.alias_target(p,self.root,[self.root],self.stop),self.a)

    @unittest.skipUnless(shutil.which('uncompress'),'uncompress unavailable')
    def test_real_compress_alias(self):
        # UNIX compress header and short literal LZW codes, 9 bits LSB first.
        raw=b'.so man1/a.1\n'; packed=sum(c << (9*i) for i,c in enumerate(raw))
        p=self.a.parent/'compress.1.Z'; p.write_bytes(b'\x1f\x9d\x90'+packed.to_bytes((len(raw)*9+7)//8,'little'))
        self.assertEqual(d.alias_target(p,self.root,[self.root],self.stop),self.a)

    def test_alias_failure_and_symlink_cycle(self):
        for name,target in [('cycle','cycle'),('missing','absent')]:
            (self.a.parent/(name+'.1')).write_text(f'.so man1/{target}.1\n')
        (self.a.parent/'loop.1').symlink_to('loop.1')
        (self.a.parent/'dangling.1').symlink_to('nonexistent.1')
        r=self.scan(); self.assertEqual(r['unavailable'],4); self.assertEqual(r['warnings'],4)

    def test_inclusion_with_trailing_content(self):
        p=self.a.parent/'include.1'; data='.so man1/a.1\n'+'\n'*5000+'.SH EXTRA\nadditional important content\n'; p.write_text(data)
        r=self.scan(); self.assertEqual(r['unavailable'],0)
        self.assertEqual(self.stored('include')['target'],str(p)); self.assertIn('additional important content',e.read_page(self.db,self.row('include')['id']))

    def test_comments_and_non_directive_space(self):
        p=self.a.parent/'comment.1'; p.write_text('.\\" comment\n.so man1/a.1\n.\\" comment\n')
        self.assertEqual(d.alias_target(p,self.root,[self.root],self.stop),self.a)
        p.write_text(' .so man1/a.1\n')
        self.assertEqual(d.alias_target(p,self.root,[self.root],self.stop),p)

    def test_schema1_compatibility(self):
        self.scan(); old=self.stored('a')
        with e.connect(self.db,False) as conn:
            conn.execute('DROP TABLE acquisition')
            conn.execute('PRAGMA user_version=1'); conn.commit()
        self.assertTrue(e.valid(self.db)); self.assertEqual(e.read_page(self.db,old['id']),old['body']); self.assertEqual(e.acquisition_details(self.db),(None,None))
        self.a.write_text('changed'); self.scan(renderer=self.partial_renderer)
        self.assertEqual(self.row('a')['id'],old['id']); self.assertEqual(self.stored('a')['signature'],old['signature']); self.assertEqual(self.row('a')['availability'],'Retained')
        with e.connect(self.db) as conn: self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],4)

    def test_export_protection_with_schema2_and_old_roots(self):
        self.add('c',root=self.other); self.scan([self.root,self.other]); self.scan([self.other])
        conf=self.base/'config'/'settings.conf'; conf.parent.mkdir(); app=self.base/'app'; app.mkdir()
        with patch.object(x,'configured_manual_paths',return_value=[self.other]):
            guard=x.build_protection(self.db,conf,app)
            for target in [self.a,self.db,self.db.parent/'last-attempt.json',conf,app/'anything']:
                with self.assertRaises(x.ExportError): guard.check(target)

    def test_lzma_decoder_memory_limit(self):
        p=self.a.parent/'large_dict.1.xz'; p.write_bytes(lzma.compress(b'.so man1/a.1\n'))
        with patch.object(d,'LZMA_MEMORY_LIMIT',1024*1024):
            r=self.scan()
        self.assertEqual(r['unavailable'],1)
        self.assertIn('Memory usage limit',self.row('large_dict')['error'])

    def test_xz_concatenated_alias_and_padding(self):
        p=self.a.parent/'concat.1.xz'
        p.write_bytes(lzma.compress(b'.so man1/')+b'\x00'*4+lzma.compress(b'a.1\n'))
        self.assertEqual(d.alias_target(p,self.root,[self.root],self.stop),self.a)

    def test_missing_conventional_and_explicit_root_diagnostics(self):
        missing=self.base/'missing'
        conventional=self.base/'conventional'
        report={'explicit_roots':[str(missing),str(self.root)]}
        with patch.object(d,'DEFAULT_ROOTS',(str(conventional),)):
            records,warnings=d.discover([self.root,missing,conventional],self.stop,report)
        self.assertEqual(len(records),2); self.assertEqual(len(warnings),1)
        self.assertIn(str(missing),warnings[0])
        self.assertTrue(any(q['path']==str(conventional) and q['state']=='Missing' for q in report['directories']))

    def test_sources_surface_reports_committed_and_failed_attempt(self):
        self.scan(); self.a.write_text('changed'); self.scan(renderer=self.partial_renderer)
        self.b.write_text('changed')
        def fail(*args): raise LibraryError('failure fixture')
        with self.assertRaises(LibraryError): self.scan(renderer=fail)
        import ast
        from types import SimpleNamespace
        source=Path(__file__).resolve().parents[1]/'applet.py'
        module=ast.parse(source.read_text())
        tab=next(n for n in module.body if isinstance(n,ast.ClassDef) and n.name=='ManpageTab')
        method=next(n for n in tab.body if isinstance(n,ast.FunctionDef) and n.name=='sources_text')
        ns={'engine':e,'sqlite3':sqlite3}
        exec(compile(ast.Module(body=[method],type_ignores=[]),str(source),'exec'),ns)
        text=ns['sources_text'](SimpleNamespace(index=self.db))
        for snippet in ('Last committed scan','Latest unsuccessful scan attempt — Failed (not committed)',
                        'Of which retained: 1','Attempt counts below were not committed',str(self.a),'transient formatter failure'):
            self.assertIn(snippet,text)



import json, re

# 0.0.7: dependency evidence, staged incremental index and validation.
class IndexIntegrity(unittest.TestCase):
    setUp=Acquisition.setUp
    tearDown=Acquisition.tearDown
    add=Acquisition.add
    renderer=staticmethod(Acquisition.renderer)
    scan=Acquisition.scan
    row=Acquisition.row
    stored=Acquisition.stored
    partial_renderer=Acquisition.partial_renderer

    def edit(self, sql, params=()):
        with e.connect(self.db,False) as db:
            db.execute(sql,params); db.commit()

    def state(self): return e.validation(self.db)['state']

    def test_missing_documents(self):
        self.scan(); self.edit('DROP TABLE documents'); self.assertEqual(self.state(),'Damaged')

    def test_missing_document_column(self):
        self.scan(); self.edit('ALTER TABLE documents DROP COLUMN signature'); self.assertEqual(self.state(),'Damaged')

    def test_missing_fts_and_repair(self):
        self.scan(); body=self.stored('a')['body']; self.edit('DROP TABLE manual_fts')
        self.assertEqual(self.state(),'Damaged'); self.assertTrue(e.valid(self.db))
        self.assertEqual(e.read_page(self.db,self.row('a')['id']),body)
        r=self.scan(); self.assertTrue(r['rebuild']); self.assertEqual(r['reused'],2); self.assertEqual(self.state(),'Ready')

    def test_intentional_fallback(self):
        self.scan(); self.edit('DROP TABLE manual_fts')
        with e.connect(self.db,False) as db:
            report=json.loads(db.execute('SELECT report FROM acquisition').fetchone()[0]); report['counts']['fts']=False
            db.execute('UPDATE acquisition SET report=?',(json.dumps(report),)); db.commit()
        self.assertEqual(self.state(),'Ready — Fallback'); self.assertTrue(e.catalogue(self.db,'aardvark'))

    def test_missing_fts_record(self):
        self.scan(); self.edit('DELETE FROM manual_fts WHERE id=?',(self.row('a')['id'],)); self.assertEqual(self.state(),'Damaged')
        self.assertTrue(e.valid(self.db)); self.assertTrue(self.scan()['rebuild']); self.assertEqual(self.state(),'Ready')

    def test_native_fts_corruption_rebuilds_without_rerender(self):
        self.scan(); before=self.stored('a')
        self.edit('DELETE FROM manual_fts_data WHERE id>10')
        state=e.validation(self.db)
        # SQLite 3.44+ detects this in quick_check; older SQLite detects it
        # with the explicit FTS integrity-check at the acquisition boundary.
        self.assertTrue(state['usable'])
        self.assertEqual(e.read_page(self.db,before['id']),before['body'])
        r=self.scan(renderer=lambda *a:self.fail('readable manual rerendered'))
        self.assertTrue(r['rebuild']); self.assertEqual((r['rendered'],r['reused']),(0,2))
        self.assertEqual(self.state(),'Ready'); self.assertTrue(e.catalogue(self.db,'aardvark'))

    def test_diagnostics_json_invalid(self):
        self.scan(); self.edit("UPDATE acquisition SET report='not json'"); self.assertEqual(self.state(),'Damaged')

    def test_diagnostics_count_invalid(self):
        self.scan()
        with e.connect(self.db,False) as db:
            report=json.loads(db.execute('SELECT report FROM acquisition').fetchone()[0]); report['counts']['readable']=999
            db.execute('UPDATE acquisition SET report=?',(json.dumps(report),)); db.commit()
        self.assertEqual(self.state(),'Damaged')

    def test_read_page_enforces_size_limit(self):
        self.scan(); ident=self.row('a')['id']
        with patch.object(e,'MAX_BODY_BYTES',1):
            with self.assertRaisesRegex(LibraryError,'size limit'): e.read_page(self.db,ident)

    def test_unsupported_schema_preserved(self):
        self.scan(); self.edit('PRAGMA user_version=999'); self.assertEqual(self.state(),'Incompatible'); before=self.db.read_bytes()
        with self.assertRaises(LibraryError): self.scan()
        self.assertEqual(before,self.db.read_bytes())

    def test_corrupt_database_preserved(self):
        self.db.parent.mkdir(); self.db.write_bytes(b'invalid sqlite'); before=self.db.read_bytes(); self.assertEqual(self.state(),'Damaged')
        with self.assertRaises(LibraryError): self.scan()
        self.assertEqual(before,self.db.read_bytes())

    def test_validation_cached_and_replaced(self):
        self.scan(); e.VALIDATION_CACHE.clear()
        with patch.object(e,'_validate',wraps=e._validate) as validate:
            self.assertTrue(e.valid(self.db)); self.assertTrue(e.valid(self.db)); e.catalogue(self.db,'aardvark')
            self.assertEqual(validate.call_count,1)
            self.edit('DROP TABLE manual_fts'); self.assertEqual(self.state(),'Damaged'); self.assertEqual(validate.call_count,2)
        self.scan(); self.assertEqual(self.state(),'Ready')

    def test_noop_sql_no_document_or_fts_writes(self):
        from contextlib import contextmanager
        self.scan(); calls=[]; actual=e.connect
        @contextmanager
        def traced(path,readonly=True):
            with actual(path,readonly) as db:
                if not readonly: db.set_trace_callback(calls.append)
                yield db
        def fail(*args): self.fail('unchanged document rendered')
        with patch.object(e,'connect',traced): r=self.scan(renderer=fail)
        writes=[q for q in calls if re.match(r'\s*(?:INSERT INTO|UPDATE|DELETE FROM)\s+(?:documents|manual_fts)\b',q,re.I) and 'integrity-check' not in q]
        self.assertEqual(writes,[]); self.assertEqual((r['reused'],r['rendered'],r['fts_updates'],r['fts_removed'],r['rebuild']),(2,0,0,0,False))

    def test_one_changed_document(self):
        self.scan(); self.a.write_text('replacement'); r=self.scan(); self.assertEqual((r['rendered'],r['fts_updates'],r['reused']),(1,1,1)); self.assertIn('replacement',e.read_page(self.db,self.row('a')['id']))

    def test_new_document(self):
        self.scan(); self.add('new'); r=self.scan(); self.assertEqual((r['added'],r['fts_updates'],r['reused']),(1,1,2))

    def test_deleted_document(self):
        self.scan(); self.a.unlink(); r=self.scan(); self.assertEqual((r['removed'],r['fts_removed'],r['fts_updates']),(1,1,0))

    def test_failed_render_retains_fts(self):
        self.scan(); old=self.stored('a'); self.a.write_text('change'); r=self.scan(renderer=self.partial_renderer)
        self.assertEqual((r['retained'],r['fts_updates']),(1,0)); self.assertEqual(self.stored('a')['body'],old['body']); self.assertTrue(e.catalogue(self.db,'aardvark'))

    def test_symlink_change(self):
        p=self.a.parent/'link.1'; p.symlink_to(self.a); self.scan(); first=self.stored('link')['signature']; p.unlink(); p.symlink_to(self.b); self.scan(); self.assertNotEqual(self.stored('link')['signature'],first)

    def test_intermediate_alias_change(self):
        p=self.a.parent/'alias.1'; p.write_text('.so man1/a.1\n'); q=self.a.parent/'chain.1'; q.write_text('.so man1/alias.1\n'); self.scan(); first=self.stored('chain')['signature']; p.write_text('.so man8/b.8\n'); self.scan(); self.assertNotEqual(self.stored('chain')['signature'],first)

    def test_ordinary_inclusion_is_not_recursively_tracked(self):
        p=self.a.parent/'include.1'; p.write_text('.TH INCLUDE 1\n.so man1/a.1\n.SH END\nend\n')
        self.scan(); old=self.stored('include')['signature']; self.a.write_text('replacement'); r=self.scan()
        self.assertEqual(self.stored('include')['signature'],old); self.assertEqual((r['rendered'],r['reused']),(1,2))

    def test_dynamic_roff_left_to_native_renderer(self):
        p=self.a.parent/'dynamic.1'; p.write_text('.TH DYNAMIC 1\n.if 1 .so man1/a.1\n'); self.scan(); r=self.scan()
        self.assertEqual((r['rendered'],r['reused']),(0,3))

    def test_formatter_change_does_not_invalidate_catalogue(self):
        self.scan()
        with patch.dict(os.environ,{'GROFF_COMMAND_PREFIX':'different formatter'}): r=self.scan()
        self.assertEqual((r['rendered'],r['reused'],r['fts_updates']),(0,2,0))

    def test_source_changes_during_render(self):
        self.scan(); old=self.stored('a'); self.a.write_text('change')
        def renderer(path,root,stop):
            text=path.read_text()
            if path==self.a: path.write_text('changed again during render')
            return text
        r=self.scan(renderer=renderer); self.assertEqual(r['retained'],1); self.assertEqual(self.stored('a')['signature'],old['signature']); self.assertIn('changed during rendering',self.stored('a')['error'])

    def test_schema2_migration(self):
        self.scan(); ident=self.row('a')['id']
        with e.connect(self.db,False) as db:
            db.execute('PRAGMA user_version=2'); db.commit()
        self.assertEqual(self.state(),'Legacy'); self.assertEqual(self.scan()['rendered'],2); self.assertEqual(self.row('a')['id'],ident); self.assertEqual(self.state(),'Ready')

    def test_aggregate_limit(self):
        self.scan(); before=self.db.read_bytes(); self.add('huge',body='z'*5000)
        with patch.object(e,'MAX_TOTAL_BYTES',1024):
            with self.assertRaisesRegex(LibraryError,'Aggregate'): self.scan()
        self.assertEqual(before,self.db.read_bytes()); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))

    def test_record_limit(self):
        self.scan(); before=self.db.read_bytes(); self.add('new')
        with patch.object(d,'MAX_RECORDS',2):
            with self.assertRaises(OverflowError): self.scan()
        self.assertEqual(before,self.db.read_bytes())

    def test_disk_space(self):
        from types import SimpleNamespace
        self.scan(); before=self.db.read_bytes()
        with patch.object(e.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(LibraryError,'disk space'): self.scan()
        self.assertEqual(before,self.db.read_bytes())

    def test_cancelled_update(self):
        self.scan(); before=self.db.read_bytes(); self.a.write_text('change')
        def progress(stage,current,total):
            if current: self.stop.set()
        with self.assertRaises(Stopped): self.scan(progress=progress)
        self.assertEqual(before,self.db.read_bytes()); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))

    def test_failed_activation(self):
        self.scan(); before=self.db.read_bytes(); self.a.write_text('change'); actual=os.replace
        def replace(src,dest,*a,**kw):
            if Path(dest).name==self.db.name: raise OSError('activation failed')
            return actual(src,dest,*a,**kw)
        with patch.object(e.os,'replace',side_effect=replace):
            with self.assertRaisesRegex(OSError,'activation failed'): self.scan()
        self.assertEqual(before,self.db.read_bytes()); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))

    def legacy_schema3(self):
        # Recreate the exact legacy storage shape with compatible 0.1.7 signatures.
        self.scan()
        with e.connect(self.db,False) as db:
            for col,typ in [('digest','TEXT'),('body_size','INTEGER'),('renderer','TEXT')]:
                db.execute(f'ALTER TABLE documents ADD COLUMN {col} {typ}')
            for ident,body in db.execute('SELECT id,body FROM documents').fetchall():
                data=body.encode('utf-8')
                db.execute('UPDATE documents SET digest=?,body_size=?,renderer=? WHERE id=?',(hashlib.sha256(data).hexdigest(),len(data),'',ident))
            db.execute('CREATE TABLE index_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.executemany('INSERT INTO index_meta VALUES (?,?)',[('generation','old'),('index_generation','old'),('fts','1'),('renderer',''),('fts_digest','legacy')])
            db.execute('PRAGMA user_version=3'); db.commit()

    def test_schema3_migration_reuses_bodies(self):
        self.legacy_schema3(); old=self.stored('a'); self.assertEqual(self.state(),'Legacy')
        self.assertEqual(e.read_page(self.db,old['id']),old['body'])
        r=self.scan(renderer=lambda *a:self.fail('compatible manual rendered'))
        self.assertEqual((r['reused'],r['rendered']),(2,0)); self.assertEqual(self.stored('a')['id'],old['id']); self.assertEqual(self.stored('a')['body'],old['body'])
        with e.connect(self.db) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],4)
            self.assertEqual(tuple(r[1] for r in db.execute('PRAGMA table_info(documents)')),e.DOCUMENT_COLUMNS)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='index_meta'").fetchone())
        self.assertEqual(self.state(),'Ready')

    def test_cancelled_schema3_migration(self):
        self.legacy_schema3(); old=self.db.read_bytes()
        def progress(stage,current,total):
            if current: self.stop.set()
        with self.assertRaises(Stopped): self.scan(progress=progress)
        self.assertEqual(self.db.read_bytes(),old); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))



# 0.0.8: unified matching, bounded presentation payloads and read scheduling.
class UnifiedSearch(unittest.TestCase):
    setUp=Backend.setUp
    tearDown=Backend.tearDown
    add=Backend.add
    render=staticmethod(Backend.render)
    scan=Backend.scan

    def query(self, text='', section='', **kwargs):
        return e.search_results(self.db,text,section,**kwargs)

    def fallback(self):
        with e.connect(self.db,False) as db:
            db.execute('DROP TABLE manual_fts')
            report=json.loads(db.execute('SELECT report FROM acquisition').fetchone()[0]); report['counts']['fts']=False
            db.execute('UPDATE acquisition SET report=?',(json.dumps(report),)); db.commit()

    def test_exact_reference_forms(self):
        self.scan()
        self.assertEqual(self.query('mount(8)')['rows'],self.query('8 mount')['rows'])
        self.assertEqual(self.query('mount(8)','2')['total'],0)

    def test_exact_name_precedes_partial_and_body(self):
        self.add('umount','1','Unmount','mount mount mount'); self.scan()
        names=[r['name'] for r in self.query('mount')['rows']]
        self.assertEqual(names[:3],['mount','mount','umount'])

    def test_multiterm_description_precedes_body(self):
        self.add('desc','1','allocation of memory','utility'); self.scan()
        names=[r['name'] for r in self.query('memory allocation')['rows']]
        self.assertLess(names.index('desc'),names.index('other'))

    def test_quoted_phrase(self):
        self.add('desc','1','allocation of memory','utility'); self.scan()
        self.assertIn('desc',[r['name'] for r in self.query('memory allocation')['rows']])
        self.assertNotIn('desc',[r['name'] for r in self.query('"memory allocation"')['rows']])

    def test_native_punctuation_tokenisation(self):
        self.add('punct','1','Utility','Use /etc/fstab and $HOME with --recursive.'); self.add('near','1','Utility','Use etc fstab and HOME with recursive.'); self.scan()
        for query in ('/etc/fstab','$HOME','--recursive'):
            names=[r['name'] for r in self.query(query)['rows']]
            self.assertIn('punct',names); self.assertIn('near',names)

    def test_shared_word_phrase_contract(self):
        self.add('desc','1','allocation of memory','utility'); self.add('punct','1','Utility','Use /etc/fstab and $HOME with --recursive.'); self.scan()
        queries=('memory allocation','"memory allocation"','--recursive','/etc/fstab','$HOME','mount(8)','mount','no-result')
        expected={q:{r['id'] for r in self.query(q)['rows']} for q in queries}
        self.fallback()
        self.assertEqual(self.query()['state']['state'],'Ready — Fallback')
        for q in queries:self.assertEqual({r['id'] for r in self.query(q)['rows']},expected[q])

    def test_section_only_complete(self):
        self.scan(); self.assertEqual(self.query('','8')['total'],1); self.assertEqual(self.query()['total'],4)

    def test_fallback_snippet(self):
        self.scan(); self.fallback(); result=self.query('memory allocation'); snippets=e.matching_snippets(self.db,'memory allocation',[r['id'] for r in result['rows']],result['key'])
        self.assertTrue(any('[memory]' in t.lower() for t in snippets.values()))

    def test_native_snippet(self):
        self.scan(); result=self.query('memory allocation'); snippets=e.matching_snippets(self.db,'memory allocation',[r['id'] for r in result['rows']],result['key'])
        self.assertTrue(any('[memory]' in t.lower() for t in snippets.values())); self.assertTrue(all(len(t)<=1024 for t in snippets.values()))

    def test_punctuation_snippet(self):
        self.scan(); result=self.query('--recursive'); snippets=e.matching_snippets(self.db,'--recursive',[r['id'] for r in result['rows']],result['key'])
        self.assertIn('[recursive]',next(iter(snippets.values())))

    def test_genuine_zero_results(self):
        self.scan(); result=self.query('absent-xyz'); self.assertEqual(result['total'],0); self.assertEqual(result['state']['state'],'Ready')

    def test_not_indexed_distinct(self):
        self.assertEqual(self.query()['state']['state'],'Not Indexed')

    def test_damaged_fts_explicitly_degraded(self):
        self.scan()
        with e.connect(self.db,False) as db:db.execute('DROP TABLE manual_fts'); db.commit()
        result=self.query('system call'); self.assertEqual(result['state']['state'],'Damaged'); self.assertFalse(result['state']['fts']); self.assertEqual(result['total'],1)

    def test_unusable_index_not_empty(self):
        self.scan()
        with e.connect(self.db,False) as db:db.execute('DROP TABLE documents'); db.commit()
        with self.assertRaises(e.SearchError):self.query('mount')

    def test_unexpected_sqlite_failure_not_fallback(self):
        self.scan(); e.validation(self.db)
        with patch.object(e,'connect',side_effect=sqlite3.OperationalError('simulated I/O failure')):
            with self.assertRaisesRegex(e.SearchError,'simulated I/O failure'):self.query('mount')

    def test_pre_cancelled_search(self):
        self.scan(); self.stop.set()
        with self.assertRaises(Stopped):self.query('mount',stop=self.stop)

    def test_generation_changes_during_search(self):
        self.scan(); replacement=self.db.with_name('replacement.sqlite3'); shutil.copy2(self.db,replacement)
        original=e._name_tier; changed=False
        def tier(*args):
            nonlocal changed
            if not changed:os.replace(replacement,self.db); changed=True
            return original(*args)
        with patch.object(e,'_name_tier',side_effect=tier):
            with self.assertRaisesRegex(e.SearchError,'changed during search'):self.query('mount')

    def test_obsolete_page_and_snippet_generation(self):
        self.scan(); result=self.query('mount'); ident=result['rows'][0]['id']; self.scan()
        for kind,args in [('page',(ident,result['key'])),('snippets',('mount',[ident],result['key']))]:
            with self.assertRaises(e.SearchError):e.execute_read(self.db,kind,args,self.stop)

    def test_worker_initial_snapshot_and_page(self):
        self.scan(); result=e.execute_read(self.db,'search',('mount','',None,False,None),self.stop)
        self.assertEqual(len(result['catalogue']),4); self.assertEqual(result['total'],3); self.assertEqual(len(result['snippets']),3)
        page=e.execute_read(self.db,'page',(result['rows'][0]['id'],result['key']),self.stop)
        self.assertIn('mount',page['body']); self.assertFalse(page['error'])
        next_result=e.execute_read(self.db,'search',('memory','',None,False,result['key']),self.stop)
        self.assertNotIn('catalogue',next_result)

    def test_mailbox_coalesces_and_cancels_active(self):
        queue=e.LatestRequests(); queue.submit('search',1,()); active=queue.take(self.stop)
        for i in range(2,1002):queue.submit('search',i,())
        self.assertTrue(active[3].is_set()); self.assertEqual(len(queue.pending),1)
        queue.complete(active); latest=queue.take(self.stop); self.assertEqual(latest[1],1001)
        queue.cancel('search'); self.assertTrue(latest[3].is_set())

    def test_mailbox_bounded_kinds_and_shutdown(self):
        queue=e.LatestRequests()
        for i in range(100):
            for kind in ('search','page','snippets'):queue.submit(kind,i,())
        self.assertEqual(len(queue.pending),3); self.stop.set(); self.assertIsNone(queue.take(self.stop))

    def test_exact_reference_snippet(self):
        self.scan(); result=self.query('8 mount')
        snippets=e.matching_snippets(self.db,'8 mount',[r['id'] for r in result['rows']],result['key'])
        self.assertEqual(next(iter(snippets.values())),'[mount(8)]')

    def test_cancelled_validation_not_cached_as_damage(self):
        self.scan(); e.VALIDATION_CACHE.clear(); original=e._validate
        def cancelled(*args,**kwargs):
            result=original(*args,**kwargs); self.stop.set(); return dict(result,state='Damaged',detail='simulated interrupted FTS check')
        with patch.object(e,'_validate',side_effect=cancelled):
            with self.assertRaises(Stopped):e.validation(self.db,stop=self.stop)
        self.assertFalse(e.VALIDATION_CACHE); self.stop.clear(); self.assertEqual(e.validation(self.db)['state'],'Ready')

    def test_active_search_cancellation(self):
        self.scan(); original=e._name_tier
        def tier(*args):
            self.stop.set(); return original(*args)
        with patch.object(e,'_name_tier',side_effect=tier):
            with self.assertRaises(Stopped):self.query('mount',stop=self.stop)

    def test_search_while_acquisition_staging(self):
        self.scan(); before=self.query('mount'); self.add('new','1','New','new unique text')
        started=threading.Event(); release=threading.Event(); errors=[]
        def render(path,root,stop):
            started.set()
            if not release.wait(5):raise RuntimeError('Test release timeout')
            return self.render(path,root,stop)
        def scan():
            try:self.scan(renderer=render)
            except Exception as exc:errors.append(exc)
        worker=threading.Thread(target=scan); worker.start()
        try:
            self.assertTrue(started.wait(5)); current=self.query('mount'); self.assertEqual(current['key'],before['key']); self.assertEqual(current['rows'],before['rows']); self.assertEqual(self.query('new unique text')['total'],0)
        finally:release.set(); worker.join(10)
        self.assertFalse(worker.is_alive()); self.assertFalse(errors); self.assertEqual(self.query('new unique text')['total'],1); self.assertNotEqual(self.query()['key'],before['key'])

    def test_snippets_cancelled(self):
        self.scan(); result=self.query('mount'); self.stop.set()
        with self.assertRaises(Stopped):e.matching_snippets(self.db,'mount',[r['id'] for r in result['rows']],result['key'],self.stop)


class SearchRestoration(unittest.TestCase):
    setUp=Backend.setUp
    tearDown=Backend.tearDown
    add=Backend.add
    render=staticmethod(Backend.render)
    scan=Backend.scan
    fallback=UnifiedSearch.fallback
    def test_short_queries_do_not_match_inside_body_or_description_words(self):
        self.add('cat','1','Concatenate files','cat is useful'); self.add('catalogue','1','Inventory','list items'); self.add('unrelated','1','Application allocation','location also tools'); self.add('ls','1','List files','ls is useful'); self.add('reference','1','Utility','See cat and ls.'); self.scan()
        for backend in ('fts','fallback'):
            if backend=='fallback':self.fallback()
            for term in ('cat','ls'):
                names=[r['name'] for r in e.catalogue(self.db,term)]
                self.assertEqual(names[0],term); self.assertIn('reference',names); self.assertNotIn('unrelated',names)
            self.assertIn('catalogue',[r['name'] for r in e.catalogue(self.db,'cat')])
    def test_native_match_not_python_body_fallback(self):
        self.scan()
        with patch.object(e,'_fallback_tier',side_effect=AssertionError('Unexpected body scan')),patch.object(e,'_fallback_snippet',side_effect=AssertionError('Unexpected fallback snippet')):
            result=e.execute_read(self.db,'search',('memory allocation','',None,False,None),self.stop)
            self.assertEqual([r['name'] for r in result['rows']],['alloc','other']); self.assertTrue(result['snippets'])
    def test_partial_name_without_fts_match_gets_name_snippet(self):
        self.add('catalogue','1','Inventory','list items'); self.scan()
        result=e.execute_read(self.db,'search',('cat','',None,False,None),self.stop)
        self.assertEqual([r['name'] for r in result['rows']],['catalogue']); self.assertEqual(next(iter(result['snippets'].values())),'[catalogue]')
    def test_ownership_request_no_longer_supported(self):
        self.scan(); mailbox=e.LatestRequests()
        with self.assertRaises(ValueError):mailbox.submit('ownership',1,())
        with self.assertRaises(ValueError):e.execute_read(self.db,'ownership',(),self.stop)
    def test_description_phrase_rank_and_cross_field_terms(self):
        self.add('desc','1','memory allocation','utility'); self.add('mixed','1','memory','allocation'); self.scan()
        rows=e.catalogue(self.db,'memory allocation'); names=[r['name'] for r in rows]; self.assertLess(names.index('desc'),names.index('mixed'))
        # Rendered body includes the NAME section; phrase matching still must not join separated words.
        self.assertNotIn('mixed',[r['name'] for r in e.catalogue(self.db,'"memory allocation"')])


def make_search_fixture(path,count,fts=True):
    """Synthetic legacy database; independent of native man or source scanning."""
    path.parent.mkdir(parents=True,exist_ok=True)
    with e.connect(path,False) as db:
        db.executescript('PRAGMA user_version=1; CREATE TABLE documents(id TEXT PRIMARY KEY,name TEXT,section TEXT,description TEXT,path TEXT,target TEXT,signature TEXT,body TEXT,error TEXT); CREATE TABLE sources(path TEXT);')
        db.execute("INSERT INTO sources VALUES('/usr/share/man')")
        def rows():
            for i in range(count):
                name=f'manual-{i:06}'; path=f'/usr/share/man/man1/{name}.1'
                yield str(i),name,'1','Synthetic utility',path,path,'signature','NAME\nSynthetic manual\nDESCRIPTION\ncommon filesystem search words.',''
        db.executemany('INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?)',rows())
        if fts:
            db.execute('CREATE VIRTUAL TABLE manual_fts USING fts5(id UNINDEXED,name,description,body)')
            db.execute('INSERT INTO manual_fts SELECT id,name,description,body FROM documents')
        db.commit()


class BoundedSearch(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.db=Path(self.tmp.name)/'search.sqlite3'; self.stop=threading.Event(); make_search_fixture(self.db,501)
    def tearDown(self):self.tmp.cleanup()
    def test_initial_snippet_batch_and_complete_metadata(self):
        result=e.execute_read(self.db,'search',('filesystem','',None,False,None),self.stop)
        self.assertEqual(result['total'],501); self.assertEqual(len(result['rows']),501); self.assertEqual(len(result['snippets']),200)
        self.assertTrue(all('body' not in row for row in result['rows']))
        more=e.execute_read(self.db,'snippets',('filesystem',[r['id'] for r in result['rows'][200:400]],result['key']),self.stop)
        self.assertEqual(len(more['snippets']),200)
    def test_global_sort(self):
        rows=e.search_results(self.db,'filesystem',sort_column='name',reverse=True)['rows']
        self.assertEqual(rows[0]['name'],'manual-000500'); self.assertEqual(rows[-1]['name'],'manual-000000')
    def test_complete_empty_catalogue(self):
        result=e.search_results(self.db); self.assertEqual(result['total'],501); self.assertEqual(result['rows'][-1]['name'],'manual-000500')
    def test_snippet_limit_even_oversized_request(self):
        result=e.search_results(self.db,'filesystem'); self.assertEqual(len(e.matching_snippets(self.db,'filesystem',[r['id'] for r in result['rows']],result['key'])),200)
    def test_full_catalogue_export_snapshot_not_snippet_limit(self):
        result=e.execute_read(self.db,'search',('filesystem','',None,False,None),self.stop)
        self.assertEqual(len(result['rows']),501); self.assertEqual(len(result['catalogue']),501)


# These tests execute the real Qt integration when PyQt6 is installed. No mock
# widget library is used as evidence of live graphical behaviour.
try:
    import PyQt6
    HAVE_QT=True
except ImportError:HAVE_QT=False

@unittest.skipUnless(HAVE_QT,'PyQt6 unavailable — live Qt gate pending')
class QtSearchIntegration(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QSettings
        from manpage_explorer.applet import ManpageTab
        self.app=QApplication.instance() or QApplication([])
        self.tmp=tempfile.TemporaryDirectory(); base=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{'XDG_CACHE_HOME':str(base/'cache'),'XDG_CONFIG_HOME':str(base/'config')}); self.env.start()
        QSettings.setPath(QSettings.Format.NativeFormat,QSettings.Scope.UserScope,str(base/'settings'))
        path=base/'cache'/'brunonlinespace'/'manpage-explorer'/'search.sqlite3'; make_search_fixture(path,501)
        self.tab=ManpageTab(); self.tab.show(); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending)
    def wait_for(self,predicate):
        import time
        deadline=time.monotonic()+8
        while not predicate() and time.monotonic()<deadline:self.app.processEvents(); time.sleep(.005)
        self.assertTrue(predicate())
    def tearDown(self):
        self.tab.read_worker.request_stop(); self.assertTrue(self.tab.read_worker.wait(5000)); self.tab.close(); self.tab.deleteLater(); self.app.processEvents(); self.env.stop(); self.tmp.cleanup()
    def test_model_and_complete_export_snapshot(self):
        self.assertEqual(self.tab.inventory_model.rowCount(),200)
        self.assertEqual(len(self.tab.get_export_records()),501)
        self.tab.inventory_model.fetchMore(); self.assertEqual(self.tab.inventory_model.rowCount(),400)
    def test_rapid_queries(self):
        for q in ('m','manual','manual-000499'):self.tab.search_entry.setText(q)
        self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending)
        self.assertEqual(self.tab.visible_records[0]['name'],'manual-000499'); self.assertEqual(len(self.tab.visible_records),1)
    def test_stale_result_ignored(self):
        old=self.tab._search_token; self.tab.search_entry.setText('manual-000500')
        self.tab._read_result(('search',old,'ok',{}))
        self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending)
        self.assertEqual(self.tab.visible_records[0]['name'],'manual-000500')
    def test_export_disabled_pending_search(self):
        from PyQt6.QtWidgets import QMessageBox
        self.tab.search_entry.setText('filesystem')
        with patch.object(QMessageBox,'information') as info:self.tab.export_catalogue(); info.assert_called_once()
    def test_page_selection(self):
        self.tab.open_id('500'); self.wait_for(lambda:not self.tab._page_pending)
        self.assertEqual(self.tab.selected_id,'500'); self.assertIn('filesystem',self.tab.page_text)
    def test_shutdown_read_worker(self):
        self.tab.search_entry.setText('filesystem'); self.tab.refresh_results(); self.tab.read_worker.request_stop(); self.assertTrue(self.tab.read_worker.wait(5000))



class DirectReader(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)/'man'; self.root.mkdir(); (self.root/'man1').mkdir(); self.db=Path(self.tmp.name)/'db'/'search.sqlite3'; self.stop=threading.Event()
        self.source=self.root/'man1'/'demo.1'; self.source.write_text('NAME\n demo - demonstration\nDESCRIPTION\n original content\n')
        self.scan()
    def tearDown(self):self.tmp.cleanup()
    def scan(self,renderer=None):return e.scan(self.db,self.stop,roots=[self.root],renderer=renderer or (lambda path,root,stop:path.read_text()))
    def page(self,ident=None,key=None):
        return e.execute_read(self.db,'page',(ident or e.catalogue(self.db)[0]['id'],key or e.generation_key(self.db)),self.stop)
    def test_every_page_request_reads_sqlite(self):
        first=self.page(); self.assertFalse(first['error'])
        with patch.object(e,'read_page',wraps=e.read_page) as read:
            self.assertEqual(self.page(),first); self.assertEqual(self.page(),first); self.assertEqual(read.call_count,2)
    def test_legacy_page_readable(self):
        legacy=self.db.parent/'legacy.sqlite3'; make_search_fixture(legacy,1)
        result=e.execute_read(legacy,'page',('0',e.generation_key(legacy)),self.stop)
        self.assertTrue(result['body'])
    def test_missing_page_reports_failure(self):
        result=self.page('absent'); self.assertTrue(result['error']); self.assertFalse(result['body'])
    def test_retained_content_readable(self):
        self.source.write_text('changed')
        other=self.source.with_name('other.1'); other.write_text('NAME\n other - other\n')
        def render(path,root,stop):
            if path==self.source:raise LibraryError('temporarily unavailable')
            return path.read_text()
        self.scan(render); record=next(r for r in e.catalogue(self.db) if r['name']=='demo'); self.assertEqual(record['availability'],'Retained')
        result=self.page(record['id']); self.assertIn('original content',result['body'])
    def test_successful_scan_invalidates_old_generation(self):
        first=self.page(); self.source.write_text('NAME\n demo - demonstration\nDESCRIPTION\n changed content\n'); self.scan(); second=self.page(first['id'])
        self.assertNotEqual(first['key'],second['key']); self.assertIn('changed content',second['body']); self.assertNotIn('original content',second['body'])
    def test_cancelled_scan_preserves_readable_page(self):
        first=self.page(); self.stop.set()
        with self.assertRaises(Stopped):self.scan()
        self.stop.clear(); self.assertEqual(self.page(),first)
    def test_external_database_replacement(self):
        first=self.page(); copy=self.db.with_name('copy.sqlite3'); copy.write_bytes(self.db.read_bytes()); copy.replace(self.db)
        with patch.object(e,'read_page',wraps=e.read_page) as read:
            result=self.page(first['id']); read.assert_called_once()
        self.assertNotEqual(result['key'],first['key']); self.assertEqual(result['body'],first['body'])
    def test_obsolete_generation_rejected(self):
        first=self.page(); self.scan()
        with self.assertRaises(e.SearchError):self.page(first['id'],first['key'])
    def test_direct_retrieval_enforces_size_limit(self):
        first=self.page()
        with patch.object(e,'MAX_BODY_BYTES',1):
            result=self.page(first['id']); self.assertIn('size limit',result['error']); self.assertFalse(result['body'])
    def test_generation_changes_during_page_retrieval(self):
        first=self.page(); original=e.read_page; replacement=self.db.with_name('copy.sqlite3'); replacement.write_bytes(self.db.read_bytes())
        def read(*args):
            body=original(*args); replacement.replace(self.db); return body
        with patch.object(e,'read_page',side_effect=read):
            with self.assertRaisesRegex(e.SearchError,'changed during retrieval'):self.page(first['id'],first['key'])


class ReaderNavigationRules(unittest.TestCase):
    @staticmethod
    def record(ident,path,state='Available',name='demo',section='1'):
        return dict(id=ident,path=path,name=name,section=section,availability=state)
    def test_configured_precedence_not_alphabetical(self):
        a=self.record('a','/a/man1/demo.1'); z=self.record('z','/z/man1/demo.1')
        self.assertEqual(e.reference_record([a,z],'demo','1',['/z','/a']),z)
    def test_exact_section_and_name(self):
        a=self.record('a','/a/man1/demo.1'); b=self.record('b','/z/man2/demo.2',section='2')
        self.assertEqual(e.reference_record([a,b],'demo','2',['/a','/z']),b); self.assertIsNone(e.reference_record([a,b],'missing','1'))
    def test_readable_reference_preferred_to_unavailable(self):
        a=self.record('a','/a/man1/demo.1','Unavailable'); z=self.record('z','/z/man1/demo.1','Retained')
        self.assertEqual(e.reference_record([a,z],'demo','1',['/a','/z']),z)
    def test_retained_respects_root_order(self):
        a=self.record('a','/a/man1/demo.1'); z=self.record('z','/z/man1/demo.1','Retained')
        self.assertEqual(e.reference_record([a,z],'demo','1',['/z','/a']),z)
    def test_legacy_precedence_deterministic_and_path_component_safe(self):
        a=self.record('a','/a-extra/man1/demo.1'); z=self.record('z','/z/man1/demo.1')
        self.assertEqual(e.reference_record([z,a],'demo','1'),a); self.assertEqual(e.reference_record([a,z],'demo','1',['/a','/z']),z)
    def test_navigation_target_does_not_commit(self):
        history=['a','b','c']; records={i:self.record(i,'/root/'+i) for i in history}
        self.assertEqual(e.history_target(history,2,-1,records),1); self.assertEqual(history,['a','b','c']); self.assertEqual(e.commit_history(history,2,'b',1),(history,1))
    def test_skip_absent_and_unavailable_history(self):
        history=['a','b','c','d']; records={'a':self.record('a','/a','Retained'),'c':self.record('c','/c','Unavailable'),'d':self.record('d','/d')}
        self.assertEqual(e.history_target(history,3,-1,records),0); self.assertIsNone(e.history_target(history,0,-1,records))
    def test_branch_and_duplicate_and_limit(self):
        self.assertEqual(e.commit_history(['a','b','c'],1,'b'),(['a','b','c'],1)); self.assertEqual(e.commit_history(['a','b','c'],1,'d'),(['a','b','d'],2))
        entries,pos=e.commit_history([str(i) for i in range(200)],199,'new'); self.assertEqual((len(entries),pos,entries[0]),(200,199,'1'))
    def test_reconcile_position_and_obsolete_target(self):
        self.assertEqual(e.reconcile_history(['a','b','c'],2,{'a':{},'c':{}}),(['a','c'],1)); self.assertEqual(e.reconcile_history(['a','b','a'],1,{'a':{}}),(['a'],0))
        with self.assertRaises(ValueError):e.commit_history(['a','b'],0,'a',1)


@unittest.skipUnless(HAVE_QT,'PyQt6 unavailable — live Qt gate pending')
class QtReaderNavigation(unittest.TestCase):
    setUp=QtSearchIntegration.setUp
    wait_for=QtSearchIntegration.wait_for
    tearDown=QtSearchIntegration.tearDown
    def open(self,ident):
        self.assertTrue(self.tab.open_id(ident)); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.assertEqual(self.tab.selected_id,ident)
    def test_history_success_and_branch(self):
        self.open('1'); self.open('2'); self.tab.navigate(-1); self.wait_for(lambda:not self.tab._page_pending); self.assertEqual(self.tab.selected_id,'1'); self.assertEqual(self.tab.history[self.tab.history_pos],'1'); self.open('3'); self.assertNotIn('2',self.tab.history[self.tab.history_pos+1:]); self.assertFalse(self.tab.forward_btn.isEnabled())
    def test_failed_navigation_does_not_commit(self):
        self.open('1'); self.open('2'); old=self.tab.history_pos
        with patch.object(e,'read_page',side_effect=LibraryError('simulated retrieval failure')):
            self.tab.navigate(-1); self.wait_for(lambda:not self.tab._page_pending)
        self.assertEqual(self.tab.history_pos,old); self.assertIsNone(self.tab.selected_id); self.assertFalse(self.tab.page_text)
    def test_rapid_selection_and_favourite_guard(self):
        self.tab.open_id('1'); self.tab.open_id('2'); self.tab.toggle_favourite(); self.assertNotIn('2',self.tab.favourites); self.wait_for(lambda:not self.tab._page_pending); self.assertEqual(self.tab.selected_id,'2'); self.tab.toggle_favourite(); self.assertIn('2',self.tab.favourites)
    def test_export_selection_changed_during_dialog(self):
        from PyQt6.QtWidgets import QFileDialog,QMessageBox
        self.open('1'); dest=Path(self.tmp.name)/'export.txt'
        def dialog(*args):self.tab.open_id('2'); return str(dest),'Plain Text'
        with patch.object(QFileDialog,'getSaveFileName',side_effect=dialog),patch.object(QMessageBox,'information') as info:self.tab.export_manual(); info.assert_called_once()
        self.assertFalse(dest.exists())
    def test_navigation_outside_filter(self):
        self.open('500'); self.tab.search_entry.setText('manual-000001'); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.open('500'); self.assertEqual(self.tab.search_entry.text(),'')
    def test_favourite_identity_and_missing_removal(self):
        self.open('1'); self.tab.toggle_favourite(); self.assertEqual(self.tab._favourite_labels['1'],'manual-000001(1)'); self.tab._record_map.pop('1'); self.tab._remember_favourites(); self.assertIn('1',self.tab.favourites); self.assertEqual(self.tab._favourite_labels['1'],'manual-000001(1)'); self.tab._remove_favourite('1'); self.assertNotIn('1',self.tab.favourites)
    def test_reference_message_catalogue_only(self):
        self.open('1'); with_status=[]
        with patch.object(self.tab,'set_status',side_effect=with_status.append):self.tab.open_reference('not-found','1')
        self.assertEqual(with_status,['not-found(1) was not found in the current catalogue.'])
    def test_history_session_only_and_legacy_history_ignored(self):
        from PyQt6.QtCore import QSettings
        from manpage_explorer.applet import ManpageTab
        settings=QSettings('brunonlinespace','Manpage Explorer')
        settings.setValue('history',['499','500']); settings.setValue('history_position',1)
        settings.setValue('favourites',['500']); settings.sync()
        previous=self.tab
        fresh=ManpageTab()
        try:
            self.tab=fresh
            self.assertEqual(fresh.history,[]); self.assertEqual(fresh.history_pos,-1)
            self.assertFalse(fresh.back_btn.isEnabled()); self.assertFalse(fresh.forward_btn.isEnabled())
            fresh.show(); self.wait_for(lambda:not fresh._search_pending and not fresh._page_pending)
            self.assertEqual(fresh.history,[fresh.selected_id]); self.assertNotIn(fresh.selected_id,('499','500'))
            self.assertFalse(fresh.back_btn.isEnabled()); self.assertFalse(fresh.forward_btn.isEnabled())
            self.assertIn('500',fresh.favourites)
            self.open('1'); self.open('2'); fresh.navigate(-1)
            self.wait_for(lambda:not fresh._page_pending); self.assertEqual(fresh.selected_id,'1')
            fresh.settings.sync()
            reopened=QSettings('brunonlinespace','Manpage Explorer')
            self.assertEqual(reopened.value('history',type=list),['499','500'])
            self.assertEqual(reopened.value('history_position',type=int),1)
        finally:
            fresh.read_worker.request_stop(); self.assertTrue(fresh.read_worker.wait(5000))
            fresh.close(); fresh.deleteLater(); self.app.processEvents(); self.tab=previous
    def test_reader_header_source_path_and_export_name(self):
        from PyQt6.QtWidgets import QFileDialog
        self.open('1'); path=self.tab.current_record()['path']
        self.assertEqual(self.tab.reader_title._full_text,path)
        self.assertIn(path,self.tab.reader_title.toolTip())
        with patch.object(QFileDialog,'getSaveFileName',return_value=('', '')) as dialog:
            self.tab.export_manual()
        self.assertEqual(dialog.call_args.args[2],'manual-000001(1).txt')
    def test_reader_header_elides_without_changing_full_path(self):
        from manpage_explorer.applet import ReaderPathLabel
        path='/usr/share/man/'+'long-directory/'*10+'example.1.gz'
        label=ReaderPathLabel(path); label.resize(180,30); label.show(); self.app.processEvents()
        try:
            self.assertIn('…',label.text()); self.assertEqual(label._full_text,path)
            label.resize(label.fontMetrics().horizontalAdvance(path)+20,30); self.app.processEvents()
            self.assertEqual(label.text(),path)
        finally:label.close(); label.deleteLater()
    def test_scroll_new_document_and_same_refresh(self):
        body='\n'.join('line '+str(i) for i in range(10000))
        with e.connect(self.tab.index,False) as db:
            db.execute("UPDATE documents SET body=? WHERE id IN ('1','2')",(body,)); db.execute("UPDATE manual_fts SET body=? WHERE id IN ('1','2')",(body,)); db.commit()
        self.tab.reload_catalogue(); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.open('1'); bar=self.tab.reader.verticalScrollBar(); bar.setValue(100); self.assertEqual(bar.value(),100)
        self.tab.open_selected(force=True); self.wait_for(lambda:not self.tab._page_pending); self.assertEqual(bar.value(),100); self.open('2'); self.assertEqual(bar.value(),0)
    def test_find_and_reference_blocked_during_pending(self):
        self.tab.open_id('2'); self.tab.find_entry.setText('filesystem')
        with patch.object(self.tab.reader,'find') as find,patch.object(self.tab,'open_id') as open_id:self.tab.find(); self.tab.open_reference('manual-000001','1'); find.assert_not_called(); open_id.assert_not_called()


# 0.1.0: real Linux subprocess lifecycle, cancellation and resource ownership.
from manpage_explorer import library_engine as lib
import time, gc, warnings

class LifecycleBackend(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.base=Path(self.tmp.name)
        self.stop=threading.Event(); self.marker=self.base/'pids'
    def tearDown(self): self.tmp.cleanup()
    def tool(self, name='fixture', mode='sleep'):
        path=self.base/name
        code=f'#!{sys.executable}\nimport os,sys,time,subprocess\n'
        if mode=='sleep':
            code+=f"child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\nopen({str(self.marker)!r},'w').write(str(os.getpid())+' '+str(child.pid))\ntime.sleep(30)\n"
        elif mode=='eof':
            code+=f"open({str(self.marker)!r},'w').write(str(os.getpid()))\nos.close(1)\ntime.sleep(30)\n"
        elif mode=='large':code+="sys.stdout.write('x'*1100000)\n"
        elif mode=='success':code+=f"print({str(self.base)!r})\n"
        path.write_text(code); path.chmod(0o700); return str(path)
    def assert_reaped(self):
        self.assertTrue(self.marker.exists())
        pids=[int(s) for s in self.marker.read_text().split()]
        self.assertFalse(Path(f'/proc/{pids[0]}').exists(), 'direct child not reaped')
        for pid in pids[1:]:
            deadline=time.monotonic()+1
            while time.monotonic()<deadline:
                try:state=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[0]
                except FileNotFoundError:break
                if state=='Z':break # orphan reaping belongs to system init
                time.sleep(.01)
            else:self.fail(f'live descendant {pid}')
    def cancel(self, fn):
        requested=[]
        def request():
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                if self.marker.exists() and self.marker.stat().st_size:break
                time.sleep(.01)
            requested.append(time.monotonic()); self.stop.set()
        t=threading.Thread(target=request); t.start(); start=time.monotonic()
        try:self.assertRaises(Stopped,fn)
        finally:t.join(4)
        self.assertTrue(requested); self.assertLess(time.monotonic()-requested[0],1)
        self.assertLess(time.monotonic()-start,4); self.assert_reaped()
    def test_manpath_cancellation_kills_group(self):
        tool=self.tool(); report={}
        with patch.object(d.shutil,'which',return_value=tool):self.cancel(lambda:d.manual_paths(report,self.stop))
        self.assertNotIn('path_failure',report)
    def test_manpath_success_order(self):
        tool=self.tool(mode='success'); report={}
        with patch.object(d.shutil,'which',return_value=tool):self.assertEqual(d.manual_paths(report,self.stop),[self.base])
        self.assertNotIn('path_failure',report)
    def test_manpath_timeout_cleanup(self):
        tool=self.tool(); report={}
        with patch.object(d.shutil,'which',return_value=tool),patch.dict(os.environ,{'MANPATH':str(self.base)}):
            start=time.monotonic(); self.assertEqual(d.manual_paths(report,self.stop),[self.base]); self.assertLess(time.monotonic()-start,7)
        self.assertIn('timed out',report['path_failure']); self.assert_reaped()
    def test_manpath_output_limit(self):
        tool=self.tool(mode='large'); report={}
        with patch.object(d.shutil,'which',return_value=tool),patch.dict(os.environ,{'MANPATH':str(self.base)}):
            self.assertEqual(d.manual_paths(report,self.stop),[self.base])
        self.assertIn('output limit',report['path_failure'])
    def test_formatter_cancellation_kills_group(self):
        tool=self.tool()
        with patch.object(lib.shutil,'which',return_value=tool):self.cancel(lambda:lib.render_manual(self.base/'x.1',self.base,self.stop))
    def test_decompressor_cancellation_kills_group(self):
        tool=self.tool(); source=self.base/'x.zst'; source.write_bytes(b'x')
        with source.open('rb') as stream,patch.object(d.shutil,'which',return_value=tool):self.cancel(lambda:d._external_read(stream,'.zst',self.stop))
    def test_decompressor_cancellation_after_stdout_eof(self):
        tool=self.tool(mode='eof'); source=self.base/'x.zst'; source.write_bytes(b'x')
        with source.open('rb') as stream,patch.object(d.shutil,'which',return_value=tool):self.cancel(lambda:d._external_read(stream,'.zst',self.stop))
    def test_mailbox_shutdown_rejects_requests(self):
        q=e.LatestRequests(); self.assertTrue(q.submit('page',1,())); active=q.take(self.stop); q.submit('search',2,()); q.close()
        self.assertTrue(active[3].is_set()); self.assertFalse(q.pending); self.assertFalse(q.submit('page',3,())); self.assertIsNone(q.take(self.stop)); q.complete(active); self.assertIsNone(q.active)
    def test_connection_explicitly_closed(self):
        path=self.base/'db'
        with e.connect(path,False) as db: db.execute('CREATE TABLE example(a)'); e._interruptible(db,self.stop)
        with self.assertRaises(sqlite3.ProgrammingError):db.execute('SELECT 1')
    def test_connection_closed_on_cancellation(self):
        path=self.base/'db'
        with self.assertRaises(Stopped):
            with e.connect(path,False) as db:
                self.stop.set(); e._interruptible(db,self.stop)
        with self.assertRaises(sqlite3.ProgrammingError):db.execute('SELECT 1')
    def test_fixture_connections_warning_free(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always',ResourceWarning)
            suite=Backend('test_no_fts_fallback'); result=unittest.TestResult(); suite.run(result); gc.collect()
            self.assertTrue(result.wasSuccessful(),str(result.errors+result.failures))
        self.assertFalse([w for w in caught if issubclass(w.category,ResourceWarning)])
    def setup_catalogue(self):
        root=self.base/'man'; (root/'man1').mkdir(parents=True); source=root/'man1'/'demo.1'; source.write_text('NAME\n demo - first\n'); path=self.base/'cache'/'search.sqlite3'
        renderer=lambda path,root,stop:path.read_text(); e.scan(path,self.stop,roots=[root],renderer=renderer)
        source.write_text('NAME\n demo - changed\n'); return path,root,renderer
    def test_cancel_during_staging_validation(self):
        path,root,renderer=self.setup_catalogue(); before=path.read_bytes(); original=e._validate
        def validate(db,**kw):
            result=original(db,**kw)
            if str(db.execute('PRAGMA database_list').fetchone()[2]).startswith(str(path.parent/'scan-')):self.stop.set()
            return result
        with patch.object(e,'_validate',side_effect=validate):self.assertRaises(Stopped,e.scan,path,self.stop,roots=[root],renderer=renderer)
        self.assertEqual(path.read_bytes(),before); self.assertFalse(list(path.parent.glob('scan-*.sqlite3*')))
    def test_cancel_after_atomic_activation_reports_success(self):
        path,root,renderer=self.setup_catalogue(); old=e.generation_key(path); replace=os.replace
        def commit(src,dst,*args,**kw):
            result=replace(src,dst,*args,**kw)
            if Path(dst).name==path.name:self.stop.set()
            return result
        with patch.object(e.os,'replace',side_effect=commit):result=e.scan(path,self.stop,roots=[root],renderer=renderer)
        self.assertTrue(self.stop.is_set()); self.assertEqual(result['updated'],1); self.assertNotEqual(e.generation_key(path),old); self.assertFalse(list(path.parent.glob('scan-*.sqlite3*')))
    def test_cancel_discovery_preserves_active_catalogue(self):
        path,root,renderer=self.setup_catalogue(); before=path.read_bytes(); tool=self.tool()
        with patch.object(d.shutil,'which',return_value=tool):self.cancel(lambda:e.scan(path,self.stop,renderer=renderer))
        self.assertEqual(path.read_bytes(),before); self.assertFalse(list(path.parent.glob('scan-*.sqlite3*')))
    def test_no_obsolete_widget_or_inheritance_construction(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/'applet.py').read_text())
        tab=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='ManpageTab')
        self.assertEqual([b.id for b in tab.bases],['QWidget'])
        names={n.attr for n in ast.walk(tab) if isinstance(n,ast.Attribute)}
        self.assertFalse(names & {'info_text','metadata_highlighter','clear_info','append_info','append_key_value','_update_info_style','replaceWidget'})
        calls={n.func.id for n in ast.walk(tab) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name)}
        self.assertNotIn('QTableWidget',calls); self.assertIn('InventoryView',calls)

@unittest.skipUnless(HAVE_QT,'PyQt6 unavailable — live Qt gate pending')
class QtLifecycle(unittest.TestCase):
    setUp=QtSearchIntegration.setUp
    wait_for=QtSearchIntegration.wait_for
    tearDown=QtSearchIntegration.tearDown
    def test_direct_shell_geometry(self):
        from PyQt6.QtWidgets import QTableWidget
        from manpage_explorer.applet import InventoryView
        self.assertFalse(self.tab.findChildren(QTableWidget)); self.assertIsInstance(self.tab.table,InventoryView)
        self.assertFalse(hasattr(self.tab,'clear_info')); self.assertFalse(hasattr(self.tab,'info_text'))
        margins=self.tab.layout().contentsMargins(); self.assertEqual((margins.left(),margins.top(),margins.right(),margins.bottom()),(12,12,12,12))
        self.assertEqual(self.tab.layout().spacing(),10); self.assertEqual(self.tab.search_entry.maximumWidth(),280); self.assertEqual(self.tab.category_dropdown.minimumWidth(),190)
    def test_repeat_scan_ownership_and_status(self):
        from manpage_explorer.applet import _workers
        def scan(path,stop,progress):
            progress('Fixture scan',1,2)
            while not stop.wait(.025):pass
            raise Stopped('stopped')
        with patch.object(e,'scan',side_effect=scan):
            for _ in range(3):
                self.tab.load_modules(); worker=self.tab.worker; self.wait_for(lambda:'Fixture scan' in self.tab.status_lbl.text())
                before=self.tab.status_lbl.text(); self.tab.set_status('Search message'); self.assertEqual(self.tab.status_lbl.text(),before)
                self.tab.cancel_worker(); self.assertIn('Stopping',self.tab.status_lbl.text()); self.tab.set_status('Export message'); self.assertIn('Stopping',self.tab.status_lbl.text())
                self.wait_for(lambda:self.tab.worker is None); self.wait_for(lambda:worker not in _workers)
                self.assertEqual(len(self.tab._owner.workers),1)
    def test_late_scan_events_rejected(self):
        self.tab.scan_result(('error','obsolete')); self.assertNotIn('obsolete',self.tab.status_lbl.text())
        self.tab.scan_progress('obsolete',1,2); self.assertNotIn('obsolete',self.tab.status_lbl.text())
    def test_shutdown_rejects_requests_and_clears_queue(self):
        self.tab.begin_shutdown(); self.assertFalse(self.tab.read_worker.submit('page',900,())); self.tab.load_modules(); self.assertIsNone(self.tab.worker)
        self.wait_for(self.tab.workers_stopped); self.assertFalse(self.tab.read_worker.queue.pending); self.assertIsNone(self.tab.read_worker.queue.active)
    def test_shutdown_during_scan_is_deferred(self):
        started=threading.Event(); release=threading.Event()
        def scan(path,stop,progress):
            started.set(); release.wait(4); raise Stopped('stopped')
        with patch.object(e,'scan',side_effect=scan):
            try:
                self.tab.load_modules(); self.wait_for(started.is_set); start=time.monotonic(); self.assertFalse(self.tab.close()); self.assertLess(time.monotonic()-start,.5)
                self.assertTrue(self.tab._closing); self.assertTrue(self.tab.worker.stop.is_set()); self.assertTrue(self.tab.isVisible())
            finally:release.set()
            self.wait_for(lambda:not self.tab.isVisible())
    def test_failed_construction_does_not_start_worker(self):
        from manpage_explorer.applet import ManpageTab, _workers
        before=set(_workers)
        with patch.object(ManpageTab,'setup_ui',side_effect=RuntimeError('fixture')):
            with self.assertRaises(RuntimeError):ManpageTab()
        self.assertEqual(before,set(_workers))
    def test_destroyed_owner_cancels_without_widget(self):
        from manpage_explorer.applet import ManpageTab, _workers
        from PyQt6 import sip
        other=ManpageTab(); owner=other._owner; worker=other.read_worker
        sip.delete(other); self.assertTrue(owner.closing); self.assertTrue(worker.stop.is_set()); self.wait_for(lambda:worker not in _workers)
        self.assertFalse(self.tab.read_worker.stop.is_set())
    def test_standalone_deferred_close(self):
        from manpage_explorer.applet import StandaloneWindow, ManpageTab
        window=StandaloneWindow(); tab=ManpageTab(); window.setCentralWidget(tab); window.show(); window.close()
        self.wait_for(lambda:not window.isVisible()); self.assertTrue(tab.workers_stopped()); window.deleteLater()

# 0.1.1: host settings and final shell verification.
@unittest.skipUnless(HAVE_QT,'PyQt6 unavailable — live Qt gate pending')
class QtParity(unittest.TestCase):
    setUp=QtSearchIntegration.setUp
    wait_for=QtSearchIntegration.wait_for
    tearDown=QtSearchIntegration.tearDown
    def test_configuration_heading_parity(self):
        from PyQt6.QtWidgets import QLabel,QTabWidget
        from manpage_explorer.applet import Options
        dlg=Options(self.tab); page=dlg.findChild(QTabWidget).widget(0); labels={w.text():w for w in page.findChildren(QLabel)}
        for name in ('Reader display','Local index'):
            self.assertTrue(labels[name].font().bold()); self.assertEqual(labels[name].font().pointSize(),QLabel('',page).font().pointSize())
        dlg.close()
    def test_zero_results_clear_selection_and_reader(self):
        self.tab.search_entry.setText('nomatches-xyz'); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.assertFalse(self.tab.table.currentIndex().isValid()); self.assertIsNone(self.tab.current_record()); self.assertIsNone(self.tab.selected_id); self.assertFalse(self.tab.reader.toPlainText()); self.assertFalse(self.tab._reader_current()); self.assertFalse(self.tab.reader_title.toolTip())
        self.tab.search_entry.clear(); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.assertIsNotNone(self.tab.selected_id)
    def test_section_zero_results(self):
        self.tab.category_dropdown.addItem('Absent section','99'); self.tab.category_dropdown.setCurrentIndex(self.tab.category_dropdown.findData('99')); self.wait_for(lambda:not self.tab._search_pending and not self.tab._page_pending); self.assertIsNone(self.tab.current_record()); self.assertFalse(self.tab.reader.toPlainText())
    def test_host_missing_and_explicit_empty(self):
        self.tab.settings.setValue('hidden_columns',['path','availability']); self.tab.apply_host_settings({'hidden_columns':[]}); self.assertEqual(self.tab.column_visibility.hidden_columns(),[]); self.tab.apply_host_settings({}); self.assertEqual(self.tab.column_visibility.hidden_columns(),['path','availability'])
    def test_host_persistence_and_callback_not_accumulated(self):
        calls=[]; self.tab.apply_host_settings({'hidden_columns':[]},calls.append); self.tab.apply_host_settings({'hidden_columns':[]},calls.append); self.tab.column_visibility._set_visible(3,False); self.assertEqual(calls,[['path']]); self.assertEqual(self.tab.settings.value('hidden_columns',type=list),['path']); self.tab.apply_host_settings({}); self.assertEqual(self.tab.column_visibility.hidden_columns(),['path'])
    def test_legacy_host_and_unknown_columns(self):
        self.tab.apply_host_settings({'hidden_columns':['path','unknown'],'availability_column_initialized':False}); self.assertEqual(self.tab.column_visibility.hidden_columns(),['path','availability']); self.tab.apply_host_settings({'hidden_columns':[c[0] for c in self.tab.columns]}); self.assertEqual(len(self.tab.column_visibility.hidden_columns()),4)
    def test_reader_scheme_independent_of_shell(self):
        from PyQt6.QtGui import QPalette,QColor
        from manpage_explorer.applet import READER_SCHEMES
        for key,scheme in READER_SCHEMES.items():
            self.tab.apply_reader_scheme(key)
            for bg,fg in (('#151719','#eeeeee'),('#ffffff','#202020')):
                self.tab.set_theme_colors(bg,fg,fg,fg,bg,fg); self.assertEqual(self.tab.scheme,key); self.assertEqual(self.tab.reader.palette().color(QPalette.ColorRole.Base),QColor(scheme['background'])); self.assertEqual(self.tab.reader.palette().color(QPalette.ColorRole.Text),QColor(scheme['foreground']))
    def test_preferences_persist(self):
        self.tab.font_size=13; self.tab.apply_reader_scheme('plain-light'); self.tab.set_orientation('vertical'); self.tab.set_reader_visible(False)
        self.assertEqual(self.tab.settings.value('reader_scheme'),'plain-light'); self.assertEqual(self.tab.settings.value('reader_font_size',type=int),13); self.assertEqual(self.tab.settings.value('orientation'),'vertical'); self.assertFalse(self.tab.settings.value('reader_visible',type=bool))
    def test_shortcut_registration(self):
        from PyQt6.QtGui import QKeySequence
        from PyQt6.QtCore import Qt
        expected=['F3','Ctrl+L','Shift+F5','Ctrl+/','Ctrl+F','Ctrl+G','Ctrl+Shift+G','Alt+Left','Alt+Right','Ctrl+D']+[f'Ctrl+{n}' for n in range(1,10)]
        self.assertEqual({s.key().toString() for s in self.tab._shortcuts},{QKeySequence(k).toString() for k in expected}); self.assertTrue(all(s.context()==Qt.ShortcutContext.WidgetWithChildrenShortcut for s in self.tab._shortcuts))
    def test_reader_tooltip_escapes_source_content(self):
        r=dict(self.tab.current_record(),path='<img src=x>'); self.tab._set_reader_tooltip(r); self.assertIn('&lt;img src=x&gt;',self.tab.reader_title.toolTip()); self.assertNotIn('<img src=x>',self.tab.reader_title.toolTip())


# 0.1.2: internal write boundaries. All fixtures use isolated local paths.
class StorageIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name); self.root=self.base/'man'; (self.root/'man1').mkdir(parents=True)
        self.source=self.root/'man1'/'example.1'; self.source.write_text('NAME\n example - sample\n')
        self.db=self.base/'cache'/'search.sqlite3'; self.stop=threading.Event()
        self.before=self.source.read_bytes()
    def scan(self,db=None,roots=None,renderer=None):
        return e.scan(db or self.db,self.stop,roots=roots or [self.root],renderer=renderer or (lambda p,r,s:p.read_text()))
    def blocked(self,db,roots=None):
        with self.assertRaisesRegex(LibraryError,'Acquisition storage rejected'):
            self.scan(db,roots)
        self.assertEqual(self.source.read_bytes(),self.before)
    def test_T01_first_scan_cache_inside_source(self):
        db=self.root/'cache'/'search.sqlite3'; self.blocked(db)
        self.assertFalse(db.parent.exists()); self.assertEqual(list(self.root.iterdir()),[self.source.parent])
    def test_cache_ancestor_of_manual_root(self):
        db=self.base/'search.sqlite3'; self.blocked(db)
        self.assertFalse(db.exists()); self.assertFalse((self.base/'scan.lock').exists())
    def test_MANPATH_outside_explicit_scan_scope(self):
        other=self.base/'configured'; other.mkdir(); db=other/'cache'/'search.sqlite3'
        with patch.dict(os.environ,{'MANPATH':str(other)}):self.blocked(db)
        self.assertFalse(db.parent.exists())
    def test_discovered_root_outside_explicit_scope(self):
        other=self.base/'configured'; other.mkdir(); db=other/'cache'/'search.sqlite3'
        with patch.object(e,'manual_paths',return_value=[other]):self.blocked(db)
        self.assertFalse(db.parent.exists())
    def test_history_root_protects_existing_index(self):
        self.scan(); saved=self.db.read_bytes(); other=self.base/'other'; (other/'man1').mkdir(parents=True)
        db=self.root/'historic-cache'/'search.sqlite3'; db.parent.mkdir(); db.write_bytes(saved)
        # The old manual root is historical, not in the new requested scope.
        self.blocked(db,[other]); self.assertEqual(db.read_bytes(),saved)
        self.assertFalse((db.parent/'scan.lock').exists()); self.assertFalse((db.parent/'last-attempt.json').exists())
    def test_symlink_cache_parent(self):
        (self.base/'link').symlink_to(self.root,target_is_directory=True)
        self.blocked(self.base/'link'/'cache'/'search.sqlite3'); self.assertFalse((self.root/'cache').exists())
    def test_symlink_cache_directory(self):
        self.db.parent.symlink_to(self.root,target_is_directory=True); self.blocked(self.db)
        self.assertFalse((self.root/'scan.lock').exists())
    def test_external_manual_symlink_target_directory(self):
        external=self.base/'external'; external.mkdir(); (self.root/'man1'/'outside').symlink_to(external,target_is_directory=True)
        self.blocked(external/'cache'/'search.sqlite3'); self.assertFalse((external/'cache').exists())
    def test_external_manual_symlink_target_file(self):
        self.db.parent.mkdir(); self.db.write_text('source target'); (self.root/'man1'/'alias.1').symlink_to(self.db)
        self.blocked(self.db); self.assertEqual(self.db.read_text(),'source target'); self.assertFalse((self.db.parent/'scan.lock').exists())
    def test_hardlinked_internal_files(self):
        self.db.parent.mkdir()
        for name in ('search.sqlite3','scan.lock','last-attempt.json','search.sqlite3-wal','search.sqlite3-shm','search.sqlite3-journal'):
            with self.subTest(name=name):
                path=self.db.parent/name; os.link(self.source,path)
                try:self.blocked(self.db); self.assertEqual(path.read_bytes(),self.before)
                finally:path.unlink()
        self.assertFalse(list(self.db.parent.iterdir()))
    def test_linked_diagnostic_never_overwritten(self):
        self.db.parent.mkdir(); attempt=self.db.parent/'last-attempt.json'; attempt.symlink_to(self.source)
        self.blocked(self.db); self.assertTrue(attempt.is_symlink()); self.assertFalse((self.db.parent/'scan.lock').exists())
    def test_nonregular_lock_rejected(self):
        self.db.parent.mkdir(); os.mkfifo(self.db.parent/'scan.lock'); self.blocked(self.db)
        self.assertFalse(self.db.exists())
    def test_config_directory_and_file_protection(self):
        guard=x.manual_protection(self.db,[self.root]); safe=self.base/'safe-config'
        self.assertEqual(x.check_internal_directory(guard,safe),safe)
        for path in (self.root/'config',self.root,self.base):
            with self.subTest(path=path),self.assertRaises(x.StorageError):x.check_internal_directory(guard,path)
        with self.assertRaises(x.StorageError):x.check_internal_file(guard,self.source)
        self.assertFalse((self.root/'config').exists())
    def test_config_hardlink_rejected(self):
        safe=self.base/'safe-config'; safe.mkdir(); config=safe/'settings.conf'; os.link(self.source,config)
        guard=x.manual_protection(self.db,[self.root]); self.assertRaises(x.StorageError,x.check_internal_file,guard,config)
        self.assertEqual(config.read_bytes(),self.before)
    def test_unsafe_TMPDIR_ignored_for_capture(self):
        seen=[]
        def renderer(path,root,stop):
            with lib.capture_file() as out:
                seen.append(os.readlink(f'/proc/self/fd/{out.fileno()}')); out.write(b'capture'); out.flush()
            self.assertEqual(lib.capture_environment()['TMPDIR'],str(self.db.parent)); return path.read_text()
        with patch.dict(os.environ,{'TMPDIR':str(self.root),'TEMP':str(self.root),'TMP':str(self.root)}):self.scan(renderer=renderer)
        self.assertTrue(seen); self.assertTrue(all(str(self.db.parent) in name for name in seen)); self.assertEqual(list(self.root.iterdir()),[self.source.parent])
    def test_directory_replaced_during_rendering(self):
        self.scan(); saved=self.db.read_bytes(); self.source.write_text('NAME\n example - changed\n'); changed=self.source.read_bytes(); moved=self.base/'moved'; triggered=[]
        def renderer(path,root,stop):
            if not triggered:
                triggered.append(True); self.db.parent.rename(moved); self.db.parent.symlink_to(self.root,target_is_directory=True)
            return path.read_text()
        with self.assertRaises((LibraryError,OSError)):self.scan(renderer=renderer)
        self.assertEqual((moved/self.db.name).read_bytes(),saved); self.assertEqual(self.source.read_bytes(),changed)
        self.assertFalse((self.root/self.db.name).exists()); self.assertFalse((self.root/'last-attempt.json').exists())
        self.assertFalse(list(self.root.glob('scan-*.sqlite3*')))
    def test_failed_path_resolution_leaves_no_files(self):
        def fail(report,stop):report['path_failure']='fixture unavailable'; return [self.root]
        with patch.object(e,'manual_paths',side_effect=fail):self.blocked(self.db)
        self.assertFalse(self.db.parent.exists())
    def test_new_root_overlap_before_activation(self):
        self.scan(); saved=self.db.read_bytes(); self.source.write_text('NAME\n example - changed\n')
        def renderer(path,root,stop):
            os.environ['MANPATH']=str(self.db.parent); return path.read_text()
        with patch.dict(os.environ,{'MANPATH':str(self.root)}):
            with self.assertRaises((LibraryError,OSError)):self.scan(renderer=renderer)
        self.assertEqual(self.db.read_bytes(),saved); self.assertFalse((self.db.parent/'last-attempt.json').exists())
    def test_settings_wrapper_rejects_before_live_qt_mutation(self):
        import weakref, hashlib
        config=self.root/'settings'/'Manpage Explorer.conf'; calls=[]; messages=[]
        class FakeSettings:
            def __init__(self,*args):pass
            def fileName(self):return str(config)
            def format(self):return 0
            def value(self,key,default=None,**kw):return default
            def setValue(self,*args):calls.append(('setValue',args))
            def sync(self):calls.append(('sync',))
        class Receiver:
            def error(self,message):messages.append(message)
        owner=Receiver(); module=ast.parse((Path(__file__).resolve().parents[1]/'applet.py').read_text())
        wrapper=next(n for n in module.body if isinstance(n,ast.ClassDef) and n.name=='SafeSettings')
        ns=dict(QSettings=FakeSettings,APPLET_AUTHOR='brunonlinespace',APPLET_NAME='Manpage Explorer',Path=Path,os=os,weakref=weakref,
                manual_paths=lambda report:[self.root],manual_protection=x.manual_protection,check_internal_directory=x.check_internal_directory,
                check_internal_file=x.check_internal_file,StorageError=x.StorageError,atomic_export=x.atomic_export)
        exec(compile(ast.Module(body=[wrapper],type_ignores=[]),'<settings-wrapper>','exec'),ns)
        settings=ns['SafeSettings'](self.db,owner.error); settings.setValue('reader_scheme','plain-light'); settings.finish_initialisation(); settings.sync()
        self.assertTrue(messages); self.assertEqual(calls,[]); self.assertFalse(config.parent.exists()); self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(),hashlib.sha256(self.before).digest())
    def test_related_preferences_saved_together(self):
        import weakref
        calls=[]
        class FakeSettings:
            def __init__(self,*args): pass
            def fileName(self): return str(self.base/'settings.conf')
            def format(self): return 0
            def value(self,key,default=None,**kwargs): return default
        FakeSettings.base=self.base
        class Receiver:
            def error(self,message): self.fail(message)
        owner=Receiver(); module=ast.parse((Path(__file__).resolve().parents[1]/'applet.py').read_text())
        wrapper=next(n for n in module.body if isinstance(n,ast.ClassDef) and n.name=='SafeSettings')
        ns=dict(QSettings=FakeSettings,APPLET_AUTHOR='brunonlinespace',APPLET_NAME='Manpage Explorer',Path=Path,weakref=weakref)
        exec(compile(ast.Module(body=[wrapper],type_ignores=[]),'<settings-wrapper>','exec'),ns)
        settings=ns['SafeSettings'](self.db,owner.error)
        def flush():
            if settings._pending:
                calls.append(dict(settings._pending)); settings._pending.clear()
        settings._flush=flush; settings.finish_initialisation()
        settings.setValues({'reader_scheme':'plain-light','reader_font_size':12})
        self.assertEqual(calls,[{'reader_scheme':'plain-light','reader_font_size':12}])
        settings.sync(); self.assertEqual(len(calls),1)

    def test_navigation_has_no_settings_dependency(self):
        module=ast.parse((Path(__file__).resolve().parents[1]/'applet.py').read_text())
        tab=next(n for n in module.body if isinstance(n,ast.ClassDef) and n.name=='ManpageTab')
        methods={n.name:n for n in tab.body if isinstance(n,ast.FunctionDef)}
        self.assertNotIn('_save_history',methods)
        self.assertFalse(any(isinstance(n,ast.Constant) and n.value in ('history','history_position') for n in ast.walk(tab)))
        from types import SimpleNamespace
        ns={'engine':e}
        exec(compile(ast.Module(body=[methods['_commit_navigation']],type_ignores=[]),'<navigation>','exec'),ns)
        calls=[]; owner=SimpleNamespace(history=[],history_pos=-1,update_nav=lambda:calls.append(True))
        commit=ns['_commit_navigation']; commit(owner,'a'); commit(owner,'b'); commit(owner,'a',0); commit(owner,'c')
        self.assertEqual((owner.history,owner.history_pos),(['a','c'],1)); self.assertEqual(len(calls),4)

    def test_ordinary_safe_custom_cache_and_cancel(self):
        self.scan(); saved=self.db.read_bytes(); self.assertTrue(e.valid(self.db)); self.stop.set()
        with self.assertRaises(Stopped):self.scan()
        self.assertEqual(self.db.read_bytes(),saved); self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))

@unittest.skipUnless(HAVE_QT,'PyQt6 unavailable — settings runtime gate pending')
class QtStorageIsolation(unittest.TestCase):
    def setUp(self):
        import weakref
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QSettings
        from manpage_explorer.applet import SafeSettings
        self.app=QApplication.instance() or QApplication([]); self.QSettings=QSettings; self.SafeSettings=SafeSettings
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); self.base=Path(self.tmp.name)
        self.root=self.base/'man'; self.root.mkdir(); self.db=self.base/'cache'/'search.sqlite3'
        self.messages=[]; self.env=patch.dict(os.environ,{'MANPATH':str(self.root)}); self.env.start(); self.addCleanup(self.env.stop)
    def notify(self,message):self.messages.append(message)
    def settings(self,folder):
        self.QSettings.setPath(self.QSettings.Format.NativeFormat,self.QSettings.Scope.UserScope,str(folder))
        return self.SafeSettings(self.db,self.notify)
    def test_unsafe_settings_no_deferred_write(self):
        cfg=self.root/'config'; settings=self.settings(cfg); settings.setValue('reader_scheme','plain-light'); settings.finish_initialisation(); settings.sync()
        self.assertTrue(self.messages); self.assertFalse(cfg.exists()); del settings; gc.collect(); self.app.processEvents(); self.assertFalse(cfg.exists())
    def test_safe_settings_persist_to_actual_file(self):
        cfg=self.base/'config'; settings=self.settings(cfg); settings.setValue('reader_scheme','plain-light'); settings.finish_initialisation(); settings.sync()
        self.assertFalse(self.messages); self.assertTrue(Path(settings.fileName()).is_file())
        reopened=self.QSettings('brunonlinespace','Manpage Explorer'); self.assertEqual(reopened.value('reader_scheme'),'plain-light')
    def test_rejected_settings_preserve_previous_file(self):
        cfg=self.base/'config'; settings=self.settings(cfg); settings.setValue('reader_scheme','plain-light'); settings.finish_initialisation(); path=Path(settings.fileName()); before=path.read_bytes()
        with patch.dict(os.environ,{'MANPATH':str(cfg)}):settings.setValue('reader_scheme','plain-dark'); settings.sync(); self.app.processEvents()
        self.assertTrue(self.messages); self.assertEqual(path.read_bytes(),before)


# 0.1.3: T02 — freshness across discovery, reuse and catalogue activation.
class CacheFreshness(unittest.TestCase):
    setUp=Acquisition.setUp
    tearDown=Acquisition.tearDown
    add=Acquisition.add
    renderer=staticmethod(Acquisition.renderer)
    scan=Acquisition.scan
    row=Acquisition.row
    stored=Acquisition.stored
    partial_renderer=Acquisition.partial_renderer

    def after_discovery(self, mutate, renderer=None):
        actual=e.discover
        def discover_then_change(*args,**kwargs):
            result=actual(*args,**kwargs)
            mutate()
            return result
        with patch.object(e,'discover',side_effect=discover_then_change):
            return self.scan(renderer=renderer)

    def after_stage_validation(self, mutate):
        actual=e._validate
        changes=[]
        def validate_then_change(db,**kwargs):
            result=actual(db,**kwargs)
            name=Path(db.execute('PRAGMA database_list').fetchone()[2]).name
            if name.startswith('scan-'):
                changes.append(name)
                mutate()
            return result
        try:
            with patch.object(e,'_validate',side_effect=validate_then_change):
                return self.scan()
        finally:
            self.assertEqual(len(changes),1)

    def assert_preserved(self, before, message=None):
        self.assertEqual(self.db.read_bytes(),before)
        self.assertFalse(list(self.db.parent.glob('scan-*.sqlite3*')))
        if message:
            committed,attempt=e.acquisition_details(self.db)
            self.assertIsNotNone(committed)
            self.assertEqual(attempt['state'],'Failed')
            self.assertIn(message,attempt['message'])

    def test_t02_change_after_discovery_reacquired(self):
        self.scan(); old=self.stored('a')
        result=self.after_discovery(lambda:self.a.write_text('fresh replacement content'))
        current=self.stored('a')
        self.assertEqual(current['body'],'fresh replacement content')
        self.assertNotEqual(current['signature'],old['signature'])
        self.assertEqual(current['error'],'')
        self.assertEqual(self.row('a')['availability'],'Available')
        self.assertEqual((result['reused'],result['rendered'],result['updated'],result['fts_updates']),(1,1,1,1))
        self.assertTrue(e.catalogue(self.db,'fresh replacement'))
        self.assertFalse(e.catalogue(self.db,'aardvark'))

    def test_ordinary_include_change_does_not_trigger_recursive_analysis(self):
        p=self.a.parent/'include.1'; p.write_text('.TH INCLUDE 1\n.so man1/a.1\n.SH END\nend\n')
        def render(path,root,stop):
            return path.read_text()+(self.a.read_text() if path==p else '')
        self.scan(renderer=render); old=self.stored('include')
        result=self.after_discovery(lambda:self.a.write_text('new included content'),renderer=render)
        self.assertEqual(self.stored('include')['body'],old['body'])
        self.assertEqual(self.stored('include')['signature'],old['signature'])
        self.assertEqual((result['reused'],result['rendered'],result['updated']),(2,1,1))

    def test_pure_alias_changed_after_discovery(self):
        p=self.a.parent/'alias.1'; p.write_text('.so man1/a.1\n')
        self.scan(); old=self.stored('alias')
        result=self.after_discovery(lambda:p.write_text('.so man8/b.8\n'))
        current=self.stored('alias')
        self.assertEqual(current['target'],str(self.b))
        self.assertEqual(current['body'],self.b.read_text())
        self.assertNotEqual(current['signature'],old['signature'])
        self.assertEqual((result['reused'],result['rendered']),(2,1))

    def test_symlink_retargeted_after_discovery(self):
        p=self.a.parent/'link.1'; p.symlink_to(self.a)
        self.scan(); old=self.stored('link')
        def change(): p.unlink(); p.symlink_to(self.b)
        result=self.after_discovery(change)
        current=self.stored('link')
        self.assertEqual(current['target'],str(self.b))
        self.assertEqual(current['body'],self.b.read_text())
        self.assertNotEqual(current['signature'],old['signature'])
        self.assertEqual((result['reused'],result['rendered']),(2,1))

    def test_removed_after_discovery_retains_previous_body(self):
        self.scan(); old=self.stored('a')
        # Keep the removed inode allocated to isolate freshness from the
        # independent conservative storage-identity guard (inode recycling).
        with self.a.open('rb'):
            result=self.after_discovery(self.a.unlink)
        current=self.stored('a')
        self.assertEqual((current['body'],current['signature']),(old['body'],old['signature']))
        self.assertEqual(self.row('a')['availability'],'Retained')
        self.assertIn('Source revalidation failed',current['error'])
        self.assertEqual((result['reused'],result['retained'],result['removed'],result['failed']),(1,1,0,1))

    def test_unpinned_removal_preserves_content_or_fails_closed(self):
        self.scan(); old=self.stored('a'); before=self.db.read_bytes()
        try:
            result=self.after_discovery(self.a.unlink)
        except LibraryError as exc:
            # A recycled inode may still be protected by the 0.1.2 guard.
            # Do not weaken it merely to permit this scan to commit.
            self.assertIn('protected filesystem identity',str(exc))
            self.assertEqual(self.db.read_bytes(),before)
        else:
            self.assertEqual(self.row('a')['availability'],'Retained')
            self.assertEqual(result['retained'],1)
        self.assertEqual(self.stored('a')['body'],old['body'])
        self.assertEqual(self.stored('a')['signature'],old['signature'])

    def test_failed_reacquisition_does_not_update_successful_signature(self):
        self.scan(); old=self.stored('a')
        result=self.after_discovery(lambda:self.a.write_text('changed'),renderer=self.partial_renderer)
        current=self.stored('a')
        self.assertEqual((current['body'],current['signature']),(old['body'],old['signature']))
        self.assertEqual(self.row('a')['availability'],'Retained')
        self.assertEqual((result['retained'],result['reused'],result['fts_updates']),(1,1,0))
        recovered=self.scan()
        self.assertEqual(self.stored('a')['body'],'changed')
        self.assertEqual((recovered['retained'],recovered['reused'],recovered['rendered']),(0,1,1))

    def test_new_source_removed_before_render_is_unavailable(self):
        self.scan(); new=self.add('new')
        with new.open('rb'):
            result=self.after_discovery(new.unlink)
        row=self.stored('new')
        self.assertEqual((row['body'],row['signature']),('',''))
        self.assertEqual(self.row('new')['availability'],'Unavailable')
        self.assertEqual((result['unavailable'],result['reused'],result['added']),(1,2,1))

    def test_source_changed_during_render_never_commits_new_body(self):
        self.scan(); old=self.stored('a'); self.a.write_text('first change')
        def render(path,root,stop):
            body=path.read_text()
            if path==self.a: path.write_text('second change')
            return body
        result=self.scan(renderer=render); current=self.stored('a')
        self.assertEqual((current['body'],current['signature']),(old['body'],old['signature']))
        self.assertIn('changed during rendering',current['error'])
        self.assertEqual((result['retained'],result['reused'],result['updated']),(1,1,0))

    def test_late_change_does_not_discard_successful_scan(self):
        self.scan(); before=self.stored('a')['body']
        result=self.after_stage_validation(lambda:self.a.write_text('late change'))
        self.assertEqual(result['reused'],2); self.assertEqual(self.stored('a')['body'],before)
        self.assertEqual(self.scan()['rendered'],1); self.assertEqual(self.stored('a')['body'],'late change')

    def test_new_render_late_change_commits_verified_text(self):
        self.scan(); self.a.write_text('first change')
        result=self.after_stage_validation(lambda:self.a.write_text('second late change'))
        self.assertEqual(result['updated'],1); self.assertEqual(self.stored('a')['body'],'first change')
        self.assertEqual(self.scan()['rendered'],1); self.assertEqual(self.stored('a')['body'],'second late change')

    def test_late_source_disappearance_does_not_discard_scan(self):
        self.scan(); before=self.stored('a')['body']
        with self.a.open('rb'):
            result=self.after_stage_validation(self.a.unlink)
            self.assertEqual(result['reused'],2); self.assertEqual(self.stored('a')['body'],before)
            self.assertEqual(self.scan()['removed'],1)


    def test_late_alias_change_does_not_discard_scan(self):
        p=self.a.parent/'alias.1'; p.write_text('.so man1/a.1\n'); self.scan()
        result=self.after_stage_validation(lambda:p.write_text('.so man8/b.8\n'))
        self.assertEqual(result['reused'],3); self.assertEqual(self.stored('alias')['target'],str(self.a))
        self.assertEqual(self.scan()['rendered'],1); self.assertEqual(self.stored('alias')['target'],str(self.b))

    def test_cancellation_after_staging_validation_preserves_catalogue(self):
        self.scan(); before=self.db.read_bytes(); self.a.write_text('changed')
        with self.assertRaises(Stopped): self.after_stage_validation(self.stop.set)
        self.assert_preserved(before)
        self.assertEqual(e.acquisition_details(self.db)[1]['state'],'Cancelled')

    def test_changed_roff_source_reacquired_then_reused(self):
        self.scan(); old=self.stored('a')
        result=self.after_discovery(lambda:self.a.write_text('.TH DYNAMIC 1\n.if 1 .so man8/b.8\n'))
        self.assertNotEqual(self.stored('a')['signature'],old['signature'])
        self.assertEqual((result['reused'],result['rendered']),(1,1))
        again=self.scan(); self.assertEqual((again['reused'],again['rendered'],again['fts_updates']),(2,0,0))


# 0.1.4: T03 — stored catalogue metadata, without consulting live sources.
class CatalogueMetadata(unittest.TestCase):
    setUp=Acquisition.setUp
    tearDown=Acquisition.tearDown
    add=Acquisition.add
    renderer=staticmethod(Acquisition.renderer)
    scan=Acquisition.scan
    row=Acquisition.row
    stored=Acquisition.stored
    partial_renderer=Acquisition.partial_renderer
    edit=IndexIntegrity.edit

    def assert_damaged(self, field):
        verdict=e.validation(self.db,force=True)
        self.assertEqual(verdict['state'],'Damaged',verdict)
        self.assertFalse(verdict['usable'])
        self.assertIn(field,verdict['detail'])
        return verdict

    def test_original_t03_relative_source(self):
        self.scan(); ident=self.stored('a')['id']
        self.edit("UPDATE documents SET path='relative/manual.1' WHERE name='a'")
        verdict=self.assert_damaged('document path')
        self.assertIn('relative/manual.1',verdict['detail']); self.assertIn(ident,verdict['detail'])

    def test_relative_target(self):
        self.scan(); self.edit("UPDATE documents SET target='relative/manual.1' WHERE name='a'")
        self.assert_damaged('document target')

    def test_empty_null_and_nontext_paths(self):
        self.scan()
        for field in ('path','target'):
            for value in ('',None,b'/bad/path','/bad\x00path','/','/bad/','/bad/.','/bad/..'):
                with self.subTest(field=field,value=value):
                    self.edit(f'UPDATE documents SET {field}=? WHERE name=\'a\'',(value,))
                    self.assert_damaged('document '+field)
                    self.edit(f'UPDATE documents SET {field}=? WHERE name=\'a\'',(str(self.a),))

    def test_empty_and_invalid_record_ids(self):
        self.scan()
        for ident in ('',' ','bad\x00id',None,b'bad'):
            with self.subTest(ident=ident):
                self.edit("UPDATE documents SET id=? WHERE name='a'",(ident,))
                self.assert_damaged('document identity')

    def test_identity_mismatch_preserves_catalogue(self):
        self.scan(); ident=self.stored('a')['id']; wrong='f'*64
        self.edit('UPDATE documents SET id=? WHERE id=?',(wrong,ident))
        # The metadata error must precede the derived FTS consistency checks.
        self.assertIn('does not match source path',self.assert_damaged('document identity')['detail'])
        before=self.db.read_bytes()
        with self.assertRaisesRegex(LibraryError,'Invalid document identity'): self.scan()
        self.assertEqual(self.db.read_bytes(),before)

    def test_absolute_source_with_wrong_identity(self):
        self.scan(); self.edit("UPDATE documents SET path=? WHERE name='a'",(str(self.root/'man1'/'different.1'),))
        self.assert_damaged('does not match source path')

    def test_malformed_recorded_directory(self):
        self.scan()
        for value in ('relative','',None,'/bad\x00root',b'/bad/root'):
            with self.subTest(value=value):
                self.edit('UPDATE sources SET path=?',(value,)); self.assert_damaged('recorded source directory')

    def test_malformed_acquisition_paths(self):
        self.scan()
        with e.connect(self.db) as db:
            original=json.loads(db.execute('SELECT report FROM acquisition').fetchone()[0])
        for field,value in [('directories',[dict(path='relative',state='Missing',detail='')]),('outcomes',[dict(path='/bad\x00file',state='Unavailable',detail='')]),('roots',['relative']),('explicit_roots','/not/a/list')]:
            with self.subTest(field=field):
                report=dict(original,**{field:value}); self.edit('UPDATE acquisition SET report=?',(json.dumps(report),))
                self.assert_damaged('acquisition '+field)

    def test_historical_source_and_external_target_accepted(self):
        self.scan(); external=self.base/'not-present'/'target.1'
        self.edit("UPDATE documents SET target=? WHERE name='a'",(str(external),))
        self.edit('INSERT INTO sources VALUES (?)',(str(self.base/'historic'),))
        self.a.unlink()
        self.assertTrue(e.validation(self.db,force=True)['usable'])
        self.assertEqual(e.validation(self.db)['state'],'Ready')
        self.assertIn('aardvark',e.read_page(self.db,self.stored('a')['id']))

    def test_retained_missing_source(self):
        self.scan(); self.a.write_text('changed'); self.scan(renderer=self.partial_renderer)
        self.a.unlink(); self.assertEqual(self.row('a')['availability'],'Retained')
        self.assertEqual(e.validation(self.db,force=True)['state'],'Ready')
        self.assertIn('aardvark',e.read_page(self.db,self.stored('a')['id']))

    def test_legacy_opaque_id_and_metadata(self):
        self.db.parent.mkdir(); make_search_fixture(self.db,2,fts=False)
        self.assertEqual(e.validation(self.db,force=True)['state'],'Legacy')
        self.assertIn('Synthetic manual',e.read_page(self.db,'0'))
        self.edit("UPDATE documents SET path='relative' WHERE id='0'")
        self.assert_damaged('document path')

    def test_validator_does_not_consult_source_files(self):
        self.scan()
        with e.connect(self.db) as db:
            with patch.object(Path,'stat',side_effect=AssertionError('filesystem stat')), patch.object(Path,'resolve',side_effect=AssertionError('filesystem resolution')), patch.object(Path,'open',side_effect=AssertionError('filesystem read')), patch.object(subprocess,'Popen',side_effect=AssertionError('subprocess')):
                self.assertEqual(e._validate(db)['state'],'Ready')

    def test_ordinary_unchanged_rescan(self):
        self.scan(); result=self.scan()
        self.assertEqual((result['reused'],result['rendered'],result['fts_updates']),(2,0,0))
        self.assertEqual(e.validation(self.db,force=True)['state'],'Ready')


# 0.1.5: hard capture limits without changing native rendering semantics.
class BoundedOutput(unittest.TestCase):
    setUp=LifecycleBackend.setUp
    tearDown=LifecycleBackend.tearDown
    assert_reaped=LifecycleBackend.assert_reaped
    cancel=LifecycleBackend.cancel

    def fixture(self, body):
        tool=self.base/'formatter'
        tool.write_text(f'#!{sys.executable}\nimport os,sys,time,subprocess\n'+body)
        tool.chmod(0o700)
        return str(tool)

    def render(self, body):
        tool=self.fixture(body)
        with patch.object(lib.shutil,'which',return_value=tool):
            return lib.render_manual(self.base/'sample.1',self.base,self.stop)


    def decompress(self,body):
        tool=self.fixture(body)
        source=self.base/'sample.zst'; source.write_bytes(b'fixture')
        with source.open('rb') as stream,patch.object(d.shutil,'which',return_value=tool):
            return d._external_read(stream,'.zst',self.stop)


    def test_formatter_stdout_over_limit(self):
        with self.assertRaisesRegex(LibraryError,'output limit'):
            self.render("sys.stdout.buffer.write(b'x'*(8*1024*1024+1))\n")

    def test_formatter_stderr_over_limit(self):
        with self.assertRaisesRegex(LibraryError,'output limit'):
            self.render("sys.stderr.buffer.write(b'x'*(1024*1024+1))\nprint('NAME')\n")

    def test_formatter_stdout_exact_limit(self):
        text=self.render("sys.stdout.buffer.write(b'x'*(8*1024*1024-1)+b'\\n')\n")
        self.assertEqual(len(text.encode()),8*1024*1024)
        self.assertTrue(text.endswith('\n'))

    def test_simultaneous_stdout_stderr_at_limit(self):
        text=self.render("for i in range(16):\n os.write(1,b'NAME\\n')\n os.write(2,b'e'*65536)\n")
        self.assertEqual(text,'NAME\n'*16)



    def test_decompression_exact_limit(self):
        data=self.decompress("sys.stdout.buffer.write(b'x'*(16*1024*1024))\n")
        self.assertEqual(len(data),16*1024*1024)

    def test_decompression_over_limit(self):
        with self.assertRaisesRegex(ValueError,'size limit'):
            self.decompress("sys.stdout.buffer.write(b'x'*(16*1024*1024+1))\n")

    def test_capture_rejects_before_buffer_append(self):
        # Read no more than remaining capacity + one sentinel byte. A spy on
        # bytearray.extend proves the overflowing byte is never accumulated.
        real_read=os.read
        reads=[]; appended=[]
        class TracedBuffer(bytearray):
            def extend(self,data):
                super().extend(data); appended.append(len(self))
        tool=self.fixture("sys.stdout.buffer.write(b'x'*2097152)\n")
        with subprocess.Popen([tool],stdout=subprocess.PIPE,start_new_session=True) as proc:
            def read(fd,n):
                chunk=real_read(fd,n); reads.append((n,len(chunk))); return chunk
            try:
                with patch.object(lib,'bytearray',TracedBuffer,create=True),patch.object(lib.os,'read',side_effect=read):
                    with self.assertRaisesRegex(LibraryError,'output limit'):
                        lib.collect_output(proc,self.stop,time.monotonic()+3,((proc.stdout,65536),))
            finally:lib.reap_process(proc)
        self.assertEqual(sum(n for _,n in reads),65537)
        self.assertEqual(max(appended),65536)

    def test_normal_rendered_text_and_error(self):
        body="os.write(1,b'\\nN\\x08NAME\\n  sample  \\n\\n')\nos.write(2,b'benign warning')\n"
        with patch.object(lib,'capture_file',side_effect=AssertionError('capture file used')):
            self.assertEqual(self.render(body),'NAME\n  sample\n')
        with self.assertRaisesRegex(LibraryError,'fixture failure'):
            self.render("os.write(2,b'fixture failure')\nsys.exit(7)\n")

    def test_timeout_after_both_streams_close(self):
        tool=self.fixture(f"open({str(self.marker)!r},'w').write(str(os.getpid()))\nos.close(1)\nos.close(2)\ntime.sleep(30)\n")
        with subprocess.Popen([tool],stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True) as proc:
            try:
                with self.assertRaisesRegex(LibraryError,'timed out'):
                    lib.collect_output(proc,self.stop,time.monotonic()+.5,((proc.stdout,65536),(proc.stderr,65536)))
            finally: lib.reap_process(proc)
        self.assert_reaped()

    def test_render_cancel_during_output_kills_group(self):
        body=f"child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\nopen({str(self.marker)!r},'w').write(str(os.getpid())+' '+str(child.pid))\nwhile True:\n os.write(1,b'x'*1024)\n time.sleep(.01)\n"
        tool=self.fixture(body)
        with patch.object(lib.shutil,'which',return_value=tool):
            self.cancel(lambda:lib.render_manual(self.base/'x.1',self.base,self.stop))

    def test_overflow_kills_child_group(self):
        body=f"child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])\nopen({str(self.marker)!r},'w').write(str(os.getpid())+' '+str(child.pid))\nos.write(1,b'x'*(8*1024*1024+1))\ntime.sleep(30)\n"
        with self.assertRaisesRegex(LibraryError,'output limit'):self.render(body)
        self.assert_reaped()

    def test_overflow_preserves_prior_manual(self):
        root=self.base/'man'; (root/'man1').mkdir(parents=True)
        a=root/'man1/a.1'; a.write_text('NAME\n a - previous\n')
        b=root/'man1/b.1'; b.write_text('NAME\n b - readable\n')
        path=self.base/'cache'/'search.sqlite3'
        tool=self.fixture("if sys.argv[-1].endswith('/a.1'):\n sys.stdout.buffer.write(b'x'*(8*1024*1024+1))\nelse:\n print('NAME\\n b - readable')\n")
        def renderer(p,r,s):return p.read_text()
        e.scan(path,self.stop,roots=[root],renderer=renderer)
        a.write_text('NAME\n a - changed\n')
        def overflow(p,r,s):
            with patch.object(lib.shutil,'which',return_value=tool):return lib.render_manual(p,r,s)
        result=e.scan(path,self.stop,roots=[root],renderer=overflow)
        self.assertEqual(result['retained'],1)
        row=next(r for r in e.catalogue(path) if r['name']=='a')
        self.assertEqual(row['availability'],'Retained')
        self.assertIn('previous',e.read_page(path,row['id']))
        self.assertIn('output limit',row['error'])


if __name__=='__main__':unittest.main(verbosity=2)

# 0.1.6: normal acquisition and bounded alias handling, no formatter probing.
class HarvestSimplification(unittest.TestCase):
    setUp=Acquisition.setUp
    tearDown=Acquisition.tearDown
    add=Acquisition.add
    renderer=staticmethod(Acquisition.renderer)
    scan=Acquisition.scan
    row=Acquisition.row
    stored=Acquisition.stored

    def test_external_alternatives_chain_and_protection(self):
        external=self.other/'java.1'; external.write_text('NAME\n java - external manual\n')
        alternatives=self.base/'alternatives'; alternatives.mkdir()
        link=alternatives/'java.1'; link.symlink_to(external)
        (self.a.parent/'java.1').symlink_to(link)
        result=self.scan()
        self.assertEqual(result['unavailable'],0)
        self.assertEqual(self.stored('java')['target'],str(external))
        self.assertEqual(self.stored('java')['body'],external.read_text())
        guard=x.manual_protection(self.db,[self.root])
        with self.assertRaises(x.StorageError):x.check_internal_file(guard,external)
        external.write_text('changed java manual')
        self.assertEqual(self.scan()['rendered'],1)
        self.assertEqual(self.stored('java')['body'],'changed java manual')

    def test_cross_root_compressed_so_alias(self):
        target=self.other/'man7'/'man-pages.7.gz'; target.parent.mkdir()
        target.write_bytes(gzip.compress(b'NAME\n man-pages - overview\n'))
        alias=self.root/'man7'/'man.7'; alias.parent.mkdir(); alias.write_text('.so man7/man-pages.7\n')
        def render(p,r,s): return gzip.decompress(p.read_bytes()).decode() if p.suffix=='.gz' else p.read_text()
        result=self.scan([self.root,self.other],renderer=render)
        self.assertEqual(result['unavailable'],0)
        self.assertEqual(self.stored('man')['target'],str(target))
        self.assertIn('overview',self.stored('man')['body'])
        self.assertEqual(self.scan([self.root,self.other],renderer=render)['rendered'],0)

    def test_distinct_missing_cycle_and_nonregular_diagnostics(self):
        (self.a.parent/'cycle.1').write_text('.so man1/cycle.1\n')
        (self.a.parent/'missing.1').write_text('.so man1/missing-target.1\n')
        (self.a.parent/'directory.1').symlink_to(self.other,target_is_directory=True)
        result=self.scan()
        self.assertEqual(result['unavailable'],3)
        self.assertIn('Alias cycle',self.stored('cycle')['error'])
        self.assertIn('Missing .so target',self.stored('missing')['error'])
        self.assertIn('regular source',self.stored('directory')['error'])

    def test_no_formatter_version_invocation_and_commit(self):
        tool=self.base/'man-fixture'; marker=self.base/'version-called'
        tool.write_text(f'#!{sys.executable}\nimport sys,pathlib\nif "--version" in sys.argv:\n pathlib.Path({str(marker)!r}).touch(); sys.exit(2)\nprint(pathlib.Path(sys.argv[-1]).read_text())\n')
        tool.chmod(0o700)
        real_which=shutil.which
        def which(name): return str(tool) if name=='man' else real_which(name)
        with patch.object(lib.shutil,'which',side_effect=which):
            first=self.scan(renderer=lib.render_manual)
            tool.write_text(tool.read_text()+'# formatter changed\n')
            second=self.scan(renderer=lib.render_manual)
        self.assertEqual((first['rendered'],second['reused']),(2,2))
        self.assertFalse(marker.exists())
        self.assertEqual(e.validation(self.db)['state'],'Ready')

    def test_legacy_fingerprint_signature_reacquired_once(self):
        self.scan()
        with e.connect(self.db,False) as db:
            db.execute("UPDATE documents SET signature='old-cryptographic-signature'"); db.commit()
        self.assertEqual(self.scan()['rendered'],2)
        self.assertEqual(self.scan()['reused'],2)
