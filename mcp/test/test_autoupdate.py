"""索引の自動更新のテスト: 一時フォルダの小さなプロジェクトを ltidx で索引にし、server.py を起動して、
ソースを変えた後の呼び出しで作り直されることを確かめる。ltidx.exe が要る(無ければ飛ばす)。

usage: python -I -m unittest discover -s mcp/test   (リポジトリのルートで)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, '..', 'server.py')
AUTOUPDATE = os.path.join(HERE, '..', 'autoupdate.py')
LTIDX = os.environ.get('LTIDX') or os.path.join(HERE, '..', '..', 'indexer', 'build', 'ltidx.exe')


# CRI_REQUIRE_LTIDX=1(CI の ltidx のジョブ)のときは飛ばさず、ltidx.exe が無ければ失敗させる
need_ltidx = unittest.skipUnless(os.path.exists(LTIDX) or os.environ.get('CRI_REQUIRE_LTIDX'), 'ltidx.exe is not built')


class Project:
    """一時フォルダの小さなプロジェクト(a.cpp と h.h)を ltidx で索引にしたもの。"""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='cri')
        self.dir = os.path.join(self.root, '.index')
        self.index = os.path.join(self.dir, 'index.tsv')
        self.cmds = []
        self.proc = None
        self.write('h.h', '#pragma once\nvoid Shared();\n')
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\n', tu=True)
        os.makedirs(self.dir)
        r = subprocess.run([LTIDX, '-p', self.root, '-root', self.root, '-o', self.index],
                           capture_output=True, text=True, encoding='utf-8', errors='replace')
        self.assertEqual(r.returncode, 0, r.stderr)
        time.sleep(0.05)  # 以後の書き込みが、確実に索引より新しくなるように

    def tearDown(self):
        if self.proc:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
            self.proc.stdout.close()
        deadline = time.time() + 60  # 裏の作り直しが終わるのを待ってから消す
        while os.path.exists(os.path.join(self.dir, 'update.lock')) and time.time() < deadline:
            time.sleep(0.1)
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, rel, text, tu=False):
        with open(os.path.join(self.root, rel), 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)
        if tu and rel not in self.cmds:
            self.cmds.append(rel)
            d = self.root.replace('\\', '/')
            with open(os.path.join(self.root, 'compile_commands.json'), 'w', encoding='utf-8') as f:
                json.dump([{'directory': d, 'file': f'{d}/{r}', 'arguments': ['cl.exe', '/c', '/std:c++17', r]}
                           for r in self.cmds], f)

    def recipe(self, cdb=None):
        with open(self.index + '.recipe.json', 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'root': self.root, 'cdb': cdb or self.root, 'out': self.index, 'jobs': 2,
                       'makeCdb': None}, f)

    def serve(self, wait):
        self.proc = subprocess.Popen([sys.executable, '-I', SERVER, '--root', self.root, '--auto-update-wait', str(wait)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def refs(self, name):
        msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'refs', 'arguments': {'name': name}}}
        self.proc.stdin.write((json.dumps(msg) + '\n').encode('utf-8'))
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline().decode('utf-8'))['result']['content'][0]['text']


@need_ltidx
class AutoUpdateTest(Project, unittest.TestCase):
    def test_fresh_index_is_not_rebuilt(self):
        self.recipe()
        self.serve(30)
        text = self.refs('Shared')
        self.assertNotIn('auto-update', text)
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'update.json')))

    def test_changed_file_is_reindexed_before_answering(self):
        self.recipe()
        self.serve(30)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        text = self.refs('Shared')
        self.assertIn('auto-update: rebuilt the index for 1 changed files', text)
        self.assertIn('== calls (resolved by clang): 2', text)
        self.assertNotIn('changed after indexing', text)
        text = self.refs('Shared')  # 作り直した後は、もう作り直さない
        self.assertNotIn('auto-update', text)

    def test_inactive_code_is_parsed_by_the_rebuild(self):
        # 作り直しは差分パス(無効な #if の中の解析)まで流す。足した呼び出しが無効な #if の中でも、解決済みの行として出る
        self.recipe()
        self.serve(60)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\n#ifdef FEATURE\nvoid B() { Shared(); }\n#endif\n')
        text = self.refs('Shared')
        self.assertIn('auto-update: rebuilt the index', text)
        self.assertIn('a.cpp:4  [in B]  [inactive: #if defined(FEATURE)]  | void B() { Shared(); }', text)
        self.assertTrue(os.path.exists(self.index + '.alt.tsv'))

    def test_new_tu_is_picked_up(self):
        self.recipe()
        self.serve(30)
        self.write('b.cpp', '#include "h.h"\nvoid B() { Shared(); }\n', tu=True)
        text = self.refs('Shared')
        self.assertIn('auto-update: rebuilt', text)
        self.assertIn('b.cpp:2', text)

    def test_no_wait_answers_now_and_later_call_uses_new_index(self):
        self.recipe()
        self.serve(0)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        text = self.refs('Shared')
        self.assertIn('rebuilding the index in the background', text)
        self.assertIn('== calls (resolved by clang): 1', text)  # 今の索引で答える
        deadline = time.time() + 30
        while time.time() < deadline:
            st = os.path.join(self.dir, 'update.json')
            if os.path.exists(st) and not os.path.exists(os.path.join(self.dir, 'update.lock')):
                break
            time.sleep(0.1)
        text = self.refs('Shared')
        self.assertIn('== calls (resolved by clang): 2', text)

    @unittest.skipUnless(os.name == 'nt', 'the locks rely on open files not being deletable (Windows)')
    def test_query_waits_for_index_project_result(self):
        # index-project(/cxxref-index)が update.lock を開いている間は、作り直しを始めず、それが終わりに書く update.json を
        # 待つ。書かれたらすぐ答える(待ち時間いっぱいは待たない)
        self.recipe()
        self.serve(30)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        lock = open(os.path.join(self.dir, 'update.lock'), 'x')
        msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'refs', 'arguments': {'name': 'Shared'}}}
        t0 = time.time()
        self.proc.stdin.write((json.dumps(msg) + '\n').encode('utf-8'))
        self.proc.stdin.flush()
        time.sleep(2)
        r = subprocess.run([LTIDX, '-p', self.root, '-root', self.root, '-o', self.index, '-update'], capture_output=True)
        self.assertIn(r.returncode, (0, 1))
        now = time.time()
        with open(os.path.join(self.dir, 'update.json'), 'w', encoding='utf-8') as f:
            json.dump({'started': now - 1, 'finished': now, 'ok': True, 'message': ''}, f)
        lock.close()
        os.remove(lock.name)  # index-project も、終わりにロックを消す
        text = json.loads(self.proc.stdout.readline().decode('utf-8'))['result']['content'][0]['text']
        self.assertLess(time.time() - t0, 20)
        self.assertIn('auto-update: rebuilt', text)
        self.assertIn('== calls (resolved by clang): 2', text)
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'update.log')))  # 自分では作り直していない

    def test_index_without_recipe_is_left_alone(self):
        self.serve(30)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        text = self.refs('Shared')
        self.assertIn('auto-update: off for this index', text)
        self.assertIn('changed after indexing', text)

    def test_failure_is_not_retried_until_the_next_change(self):
        self.recipe(cdb=os.path.join(self.root, 'no-such-dir'))
        self.serve(30)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        text = self.refs('Shared')
        self.assertIn('auto-update: rebuild failed', text)
        with open(os.path.join(self.dir, 'update.json'), encoding='utf-8') as f:
            first = json.load(f)['finished']
        text = self.refs('Shared')
        self.assertIn('auto-update: the last rebuild failed', text)
        with open(os.path.join(self.dir, 'update.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['finished'], first)  # 同じ失敗を繰り返していない


@need_ltidx
class SessionTest(Project, unittest.TestCase):
    """セッションの始めの確かめ(autoupdate.py --session。hook と拡張が切り離して起動するもの)。問い合わせを待たずに作り直す。"""

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.root, 'appdata')  # 信頼の登録を、利用者の %LOCALAPPDATA% から切り離す
        self.env = {k: v for k, v in os.environ.items() if k not in ('CRI_AUTO_UPDATE', 'CRI_SESSION_UPDATE')}
        self.env.update(LOCALAPPDATA=self.home, LTIDX=os.path.abspath(LTIDX))

    def trusted_recipe(self, **kw):
        self.recipe(**kw)
        r = subprocess.run([sys.executable, '-I', AUTOUPDATE, '--trust', self.index], env=self.env)
        self.assertEqual(r.returncode, 0)

    def check(self, **env):
        r = subprocess.run([sys.executable, '-I', AUTOUPDATE, '--session', self.root], env=dict(self.env, **env),
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(self.dir, 'session.json'), encoding='utf-8') as f:
            st = json.load(f)
        self.assertEqual(st['state'], 'done')
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'session.lock')))
        return st

    def calls(self):
        with open(self.index, encoding='utf-8') as f:
            return sum(1 for line in f if line.startswith('Shared\tcall'))

    def test_fresh_index_is_only_checked(self):
        self.trusted_recipe()
        st = self.check()
        self.assertEqual(st['result'], 'fresh')
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'update.json')))

    def test_changed_file_is_rebuilt_before_any_query(self):
        self.trusted_recipe()
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        st = self.check()
        self.assertEqual(st['result'], 'updated', st)
        self.assertEqual(st['changed'], 1)
        self.assertFalse(st['full'])
        self.assertEqual(self.calls(), 2)
        with open(os.path.join(self.dir, 'update.json'), encoding='utf-8') as f:
            self.assertTrue(json.load(f)['ok'])
        # 少し前に済んでいれば、次の起動(hook と拡張の両方が始めたとき)は歩かず、結果を書き換えない
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\n')
        r = subprocess.run([sys.executable, '-I', AUTOUPDATE, '--session', self.root], env=self.env, timeout=120)
        self.assertEqual(r.returncode, 0)
        with open(os.path.join(self.dir, 'session.json'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['started'], st['started'])
        self.assertEqual(self.calls(), 2)

    def test_new_tu_regenerates_with_full(self):
        self.trusted_recipe()
        self.write('b.cpp', '#include "h.h"\nvoid B() { Shared(); }\n', tu=True)
        st = self.check()
        self.assertEqual(st['result'], 'updated', st)
        self.assertTrue(st['full'])
        self.assertEqual(self.calls(), 2)

    def test_untrusted_and_turned_off(self):
        self.recipe()  # 登録しない
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        first = self.check()
        self.assertEqual(first['result'], 'untrusted')
        self.assertEqual(self.check()['started'], first['started'])  # 少し前の結果は、作り直せなかったものも繰り返さない
        self.assertEqual(self.calls(), 1)
        os.remove(os.path.join(self.dir, 'session.json'))
        self.trusted_recipe()
        st = self.check(CRI_SESSION_UPDATE='0')
        self.assertEqual(st['result'], 'off')
        self.assertEqual(self.calls(), 1)

    def test_failure_is_not_retried_until_the_next_change(self):
        self.trusted_recipe(cdb=os.path.join(self.root, 'no-such-dir'))
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        self.assertEqual(self.check()['result'], 'failed')
        os.remove(os.path.join(self.dir, 'session.json'))  # 少し前の確かめ(recent)の扱いを外す
        st = self.check()
        self.assertEqual(st['result'], 'failed-before')

    def test_malformed_state_does_not_stop_the_check(self):
        # session.json はリポジトリの中のファイル。形が崩れていても(置かれても)、確かめは止まらない
        self.trusted_recipe()
        with open(os.path.join(self.dir, 'session.json'), 'w', encoding='utf-8') as f:
            json.dump({'state': 'done', 'result': 'fresh', 'finished': 'x'}, f)
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        self.assertEqual(self.check()['result'], 'updated')

    @unittest.skipUnless(os.name == 'nt', 'the locks rely on open files not being deletable (Windows)')
    def test_running_rebuild_makes_it_busy(self):
        # 問い合わせの作り直しか index-project が update.lock を開いている間は、作り直さず、次の起動ですぐやり直す
        self.trusted_recipe()
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        with open(os.path.join(self.dir, 'update.lock'), 'x'):
            self.assertEqual(self.check()['result'], 'busy')
        self.assertEqual(self.check()['result'], 'updated')  # busy は「少し前に済んだ」に数えない
        self.assertEqual(self.calls(), 2)

    def test_busy_lock_is_respected(self):
        self.trusted_recipe()
        self.write('a.cpp', '#include "h.h"\nvoid A() { Shared(); }\nvoid B() { Shared(); }\n')
        with open(os.path.join(self.dir, 'session.lock'), 'x') as held:  # ほかの確かめが動いている(開いたまま)
            held.write('1')
            held.flush()
            r = subprocess.run([sys.executable, '-I', AUTOUPDATE, '--session', self.root], env=self.env, timeout=120)
            self.assertEqual(r.returncode, 0)
            if os.name == 'nt':  # 開いているファイルを消せないのは Windows だけ
                self.assertFalse(os.path.exists(os.path.join(self.dir, 'session.json')))
                self.assertEqual(self.calls(), 1)


if __name__ == '__main__':
    unittest.main()
