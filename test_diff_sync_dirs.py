#!/usr/bin/env python3
import os, sys, tempfile, subprocess, unittest, importlib.util, io, contextlib
from pathlib import Path
from unittest.mock import patch
SCRIPT=Path(__file__).with_name('diff_sync_dirs.py')
spec=importlib.util.spec_from_file_location('diff_sync_dirs',SCRIPT)
m=importlib.util.module_from_spec(spec); sys.modules[spec.name]=m; spec.loader.exec_module(m)
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
  self.base=Path(self.tmp.name); self.l=self.base/'USB Foto'; self.r=self.base/'NAS F'; self.l.mkdir(); self.r.mkdir()
  self.env=dict(os.environ,XDG_CACHE_HOME=str(self.base/'cache'))
 def put(self,root,rel,data,ts=1700000000):
  p=root/rel; p.parent.mkdir(parents=True,exist_ok=True); p.write_bytes(data); os.utime(p,(ts,ts)); return p
 def runcli(self,*args,lr=None,code=0,env=None):
  l,r=lr or (self.l,self.r)
  p=subprocess.run([sys.executable,str(SCRIPT),str(l),str(r),*args],capture_output=True,text=True,env=env or self.env,timeout=20)
  self.assertEqual(p.returncode,code,p.stdout+p.stderr); return p
 def test_slashes_four_combinations_and_real_copy(self):
  for ls,rs in [(False,False),(False,True),(True,False),(True,True)]:
   with self.subTest(ls=ls,rs=rs):
    p=self.put(self.l,'dir/sub/photo.jpg',b'photo'); q=self.put(self.r,'other.jpg',b'other')
    lr=(str(self.l)+('/' if ls else ''),str(self.r)+('/' if rs else ''))
    a=self.runcli('--sync','union','--no-prompt',lr=lr)
    self.assertIn(str(self.r/'dir/sub/photo.jpg'),a.stdout); self.assertFalse((self.r/'dir').exists())
    self.runcli('--sync','union','--apply','--no-prompt',lr=lr)
    self.assertEqual((self.r/'dir/sub/photo.jpg').read_bytes(),b'photo'); self.assertEqual((self.r/'dir/sub/photo.jpg').stat().st_mtime_ns,p.stat().st_mtime_ns)
    self.assertEqual((self.l/'other.jpg').read_bytes(),b'other'); self.assertFalse((self.r/self.l.name).exists()); self.assertFalse((self.l/self.r.name).exists())
    import shutil; shutil.rmtree(self.r/'dir'); (self.l/'other.jpg').unlink()
 def test_mtime_only_parallel_cache(self):
  for i in range(12):
   self.put(self.l,f'{i}.jpg',b'abc',1700000000); self.put(self.r,f'{i}.jpg',b'abc',1800000000)
  self.put(self.l,'missing.jpg',b'missing'); self.put(self.l,'conflict.jpg',b'abc'); self.put(self.r,'conflict.jpg',b'xyz',1800000000)
  args=('--fix-mtime-only','--fix-mtime','left','--hash-workers','4','--mtime-tolerance','3660')
  a=self.runcli(*args); self.assertIn('Planned touch: 12',a.stdout); self.assertIn('possible bulk copy',a.stderr); self.assertEqual((self.r/'0.jpg').stat().st_mtime,1800000000)
  b=self.runcli(*args); self.assertIn('cache 26 hits',b.stderr); self.assertIn('read 0.0 B',b.stderr)
  self.runcli(*args,'--apply'); self.assertEqual((self.r/'0.jpg').stat().st_mtime,1700000000); self.assertFalse((self.r/'missing.jpg').exists()); self.assertEqual((self.r/'conflict.jpg').read_bytes(),b'xyz')
  c=self.runcli(*args); self.assertIn('Planned touch: 0',c.stdout)
 def test_cache_invalidates(self):
  self.put(self.l,'x',b'aaa'); self.put(self.r,'x',b'aaa',1800000000)
  args=('--sync','union','--hash-on-conflict','--conflict-policy','skip')
  self.runcli(*args); self.put(self.r,'x',b'bbb',1800000000)
  a=self.runcli(*args); self.assertIn('cache 1 hits',a.stderr); self.assertIn('Changed files: 1',a.stdout)
 def test_shrink(self):
  self.put(self.l,'a',b'123456'); self.put(self.r,'a',b'1',1800000000)
  args=('--sync','union','--conflict-policy','newer','--apply')
  a=self.runcli(*args); self.assertIn('SHRINK BLOCKED',a.stderr); self.assertEqual((self.l/'a').read_bytes(),b'123456')
  self.runcli(*args,'--allow-shrink'); self.assertEqual((self.l/'a').read_bytes(),b'1'); self.assertEqual((self.l/'a').stat().st_mtime,1800000000)
 def test_size_only_and_transfer(self):
  self.put(self.l,'a',b'123'); self.put(self.r,'a',b'456',1800000000); self.put(self.l,'new',b'12345')
  a=self.runcli('--sync','union','--compare','size-only'); self.assertIn('Changed files: 0',a.stdout); self.assertIn('File bytes LEFT -> RIGHT: 5',a.stdout)
  self.runcli('--compare','size-only','--hash-on-conflict',code=2)
 def test_nested_and_same(self):
  nested=self.l/'nested'; nested.mkdir(); self.runcli('--sync','union','--apply',lr=(self.l,nested),code=1); self.runcli('--sync','union',lr=(self.l,self.l),code=1)
  alias=self.base/'alias'; alias.symlink_to(self.l,target_is_directory=True); self.runcli('--sync','union',lr=(self.l,alias),code=1)
 def test_symlink_type_conflict(self):
  outside=self.base/'outside'; outside.mkdir(); self.put(self.l,'dir/photo',b'abc'); (self.r/'dir').symlink_to(outside,target_is_directory=True)
  a=self.runcli('--sync','union','--apply'); self.assertIn('type conflict',a.stderr); self.assertFalse((outside/'photo').exists())
  self.runcli('--sync','union','--apply','--follow-symlinks',code=2)
 def test_delete_ignored_preserved(self):
  self.put(self.r,'dir/Thumbs.db',b'keep'); self.put(self.r,'dir/delete',b'bye')
  a=self.runcli('--sync','left-to-right','--delete','--ignore','Thumbs.db','--apply',code=1)
  self.assertTrue((self.r/'dir/Thumbs.db').exists()); self.assertFalse((self.r/'dir/delete').exists())
  self.runcli('--sync','left-to-right','--delete','--max-depth','1','--apply',code=2)
 def test_confirm_and_mount_guard(self):
  self.put(self.l,'a',b'abc'); self.put(self.r,'a',b'abc',1800000000)
  self.runcli('--hash-on-conflict','--confirm-hash-over','0','--no-prompt',code=1)
  self.runcli('--sync','union','--require-right-mount',str(self.r),code=1)
 def test_mtime_failure_keeps_original(self):
  src=self.put(self.l,'a',b'new data',1800000000); dst=self.put(self.r,'a',b'old',1700000000)
  def entry(p):
   st=p.stat(); return m.Entry('a','file',st.st_size,st.st_mtime_ns,m.stat_signature(st))
  op=m.Operation('UPDATE','a','left','right',entry(src),entry(dst))
  args=m.build_parser().parse_args([str(self.l),str(self.r)])
  with patch.object(m.os,'utime',side_effect=OSError('simulated timestamp failure')):
   with self.assertRaises(OSError): m.copy_file_checked(src,dst,op,args,False,False)
  self.assertEqual(dst.read_bytes(),b'old'); self.assertEqual(dst.stat().st_mtime,1700000000); self.assertEqual(list(self.r.glob('.diff-sync-*')),[])
 def test_directional_sync_delete_and_exact_mtime(self):
  p=self.put(self.l,'dir/new',b'abc',1700000000); self.put(self.r,'old',b'old'); self.put(self.r,'dir/extra',b'extra')
  self.runcli('--sync','left-to-right','--delete','--apply','--copy-mtime-tolerance','0')
  self.assertEqual((self.r/'dir/new').stat().st_mtime_ns,p.stat().st_mtime_ns); self.assertFalse((self.r/'old').exists()); self.assertFalse((self.r/'dir/extra').exists())
  self.put(self.r,'rnew',b'right'); self.runcli('--sync','right-to-left','--apply'); self.assertEqual((self.l/'rnew').read_bytes(),b'right')
 def test_no_cache_and_silent_mtime_failure(self):
  src=self.put(self.l,'a',b'new data',1800000000); dst=self.put(self.r,'a',b'old',1700000000)
  self.put(self.l,'equal',b'abc'); self.put(self.r,'equal',b'abc',1800000000)
  self.runcli('--hash-on-conflict','--no-hash-cache'); self.assertFalse((self.base/'cache').exists())
  def entry(p):
   st=p.stat(); return m.Entry('a','file',st.st_size,st.st_mtime_ns,m.stat_signature(st))
  op=m.Operation('UPDATE','a','left','right',entry(src),entry(dst)); args=m.build_parser().parse_args([str(self.l),str(self.r)])
  with patch.object(m.os,'utime',return_value=None):
   with self.assertRaisesRegex(OSError,'MTIME NOT PRESERVED'): m.copy_file_checked(src,dst,op,args,False,False)
  self.assertEqual(dst.read_bytes(),b'old'); self.assertEqual(dst.stat().st_mtime,1700000000)
 def test_remote_protocol_fake_ssh(self):
  bindir=self.base/'bin'; bindir.mkdir(); ssh=bindir/'ssh'; ssh.write_text('#!/bin/sh\nfor last do :; done\nexec /bin/sh -c "$last"\n'); ssh.chmod(0o755)
  env=dict(self.env,PATH=str(bindir)+':'+os.environ['PATH'])
  for i in range(8): self.put(self.l,f'{i}',b'abc'); self.put(self.r,f'{i}',b'abc',1800000000)
  a=self.runcli('--fix-mtime-only','--fix-mtime','left','--right-ssh','fake','--right-remote-root',str(self.r)+'/', '--hash-workers','4','--no-hash-cache',env=env)
  self.assertIn('Planned touch: 8',a.stdout); self.assertIn('Scan RIGHT (SSH)',a.stderr)
  self.runcli('--fix-mtime-only','--fix-mtime','left','--right-ssh','fake','--right-remote-root',str(self.r),'--apply',env=env,code=2)
  self.runcli('--fix-mtime-only','--fix-mtime','left','--right-ssh','fake','--right-remote-root',str(self.r),'--apply','--trust-remote-mapping',env=env)
  self.assertEqual((self.r/'0').stat().st_mtime,1700000000)
if __name__=='__main__': unittest.main(verbosity=2)
