"""index-project.ps1 の終了コードのテスト(pwsh だけで走る。ltidx は、終了コードを返すだけの偽物の .cmd に差し替える)。
- ltidx が 0 か 1(解析にエラーのあった TU がある。索引はできている)なら 0 で終える
- それ以外(2、STATUS_STACK_OVERFLOW などの異常終了)なら 2 で終え、作れなかったと知らせる(/cxxref-index がこれで成否を見る)
- 環境変数 LTIDX が無いファイルを指していれば、そう知らせて止まる

usage: python -I -m unittest discover -s scripts/test   (リポジトリのルートで)
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 'index-project.ps1')
PWSH = shutil.which('pwsh')


@unittest.skipUnless(PWSH and os.name == 'nt', 'pwsh on Windows is required')
class IndexProjectExitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='cri')
        self.cdb = os.path.join(self.tmp, 'cdb')
        os.makedirs(self.cdb)
        with open(os.path.join(self.cdb, 'compile_commands.json'), 'w') as f:
            f.write('[]')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_with(self, code):
        fake = os.path.join(self.tmp, 'ltidx.cmd')
        with open(fake, 'w', newline='\r\n') as f:
            f.write(f'@exit /b {code}\n')
        return self.index(fake)

    def index(self, ltidx, local=None):
        # 自動更新の登録(%LOCALAPPDATA%\cxxref\trusted)は、利用者のものではなく一時フォルダに書かせる
        env = dict(os.environ, LTIDX=ltidx, LOCALAPPDATA=os.path.join(self.tmp, 'local') if local is None else local)
        return subprocess.run([PWSH, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', SCRIPT,
                               '-Root', self.tmp, '-Cdb', self.cdb], capture_output=True, text=True, encoding='utf-8',
                              errors='replace', env=env, stdin=subprocess.DEVNULL)  # 出力をパイプにすると UTF-8 で書く

    def test_index_built(self):
        for code in (0, 1):
            with self.subTest(code=code):
                r = self.run_with(code)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 作り直しの記録を、この PC で作ったものとして登録した(skill からの呼び出しで自動更新される)
        self.assertEqual(len(os.listdir(os.path.join(self.tmp, 'local', 'cxxref', 'trusted'))), 1)
        self.assertNotIn('登録できませんでした', r.stdout)

    def test_tells_when_the_index_cannot_be_registered(self):
        fake = os.path.join(self.tmp, 'ltidx.cmd')
        with open(fake, 'w', newline='\r\n') as f:
            f.write('@exit /b 0\n')
        r = self.index(fake, local='')  # LOCALAPPDATA が無い: 登録を置く場所が無い
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('自動更新の対象に登録できませんでした', r.stdout)

    def test_index_not_built(self):
        for code in (2, -1073741571):  # -1073741571 = 0xC00000FD(STATUS_STACK_OVERFLOW)
            with self.subTest(code=code):
                r = self.run_with(code)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_waits_for_no_one_while_a_rebuild_holds_the_lock(self):
        # 自動の作り直し(mcp/autoupdate.py の work)が update.lock を開いている間は、何もせずに 3 で終える(同じ索引に 2 つの
        # ltidx が書かない)。持ち主のいないロック(閉じたファイル)は消して取り直し、終わったらロックを消す
        os.makedirs(os.path.join(self.tmp, '.index'))
        lock = os.path.join(self.tmp, '.index', 'update.lock')
        with open(lock, 'x'):
            r = self.run_with(0)
            self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
            self.assertIn('自動の作り直しが動いています', r.stdout)
            self.assertFalse(os.path.exists(os.path.join(self.tmp, '.index', 'index.tsv.recipe.json')))
        state = os.path.join(self.tmp, '.index', 'update.json')
        r = self.run_with(0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(lock))
        # 結果を自動の作り直しと同じ形で書く(問い合わせは、ロックが開いている間これを待つ)
        with open(state, encoding='utf-8') as f:
            st = json.load(f)
        self.assertTrue(st['ok'])
        self.assertGreaterEqual(st['finished'], st['started'])
        r = self.run_with(2)  # 失敗して終えるときもロックを消す
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(lock))
        with open(state, encoding='utf-8') as f:
            self.assertFalse(json.load(f)['ok'])

    def test_missing_ltidx_variable(self):
        r = self.index(os.path.join(self.tmp, 'none', 'ltidx.exe'))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('LTIDX', r.stdout + r.stderr)
        # ltidx の前に止まったら、自分が作った .index を残さない(残ると /cxxref-index がそこを索引のルートとみなす)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, '.index')))
        os.makedirs(os.path.join(self.tmp, '.index'))  # 前からあった .index は消さない(ロックだけ返す)
        r = self.index(os.path.join(self.tmp, 'none', 'ltidx.exe'))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(os.listdir(os.path.join(self.tmp, '.index')), [])


LTIDX = os.environ.get('LTIDX') or os.path.join(HERE, '..', '..', 'indexer', 'build', 'ltidx.exe')


@unittest.skipUnless(PWSH and os.name == 'nt' and (os.path.exists(LTIDX) or os.environ.get('CRI_REQUIRE_LTIDX')),
                     'pwsh on Windows and ltidx.exe are required')
class IndexProjectAltTest(unittest.TestCase):
    """索引を作ると、続けて差分パス(無効な #if の中の解析)が走る。-NoAlt で止められる。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='cri')
        with open(os.path.join(self.tmp, 'a.cpp'), 'w', newline='\n') as f:
            f.write('void Off();\nvoid Run() {\n#ifdef FEATURE\n  Off();\n#endif\n}\n')
        d = self.tmp.replace('\\', '/')
        with open(os.path.join(self.tmp, 'compile_commands.json'), 'w') as f:
            json.dump([{'directory': d, 'file': d + '/a.cpp', 'arguments': ['cl.exe', '/c', '/std:c++17', 'a.cpp']}], f)
        self.alt = os.path.join(self.tmp, '.index', 'index.tsv.alt.tsv')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def index(self, *more):
        return subprocess.run([PWSH, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', SCRIPT,
                               '-Root', self.tmp, '-Cdb', self.tmp, '-Jobs', '1', *more],
                              capture_output=True, text=True, errors='replace',
                              env=dict(os.environ, LTIDX=os.path.abspath(LTIDX), LOCALAPPDATA=os.path.join(self.tmp, 'local')),
                              stdin=subprocess.DEVNULL)

    def test_alt_pass_runs_after_indexing(self):
        r = self.index()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('alt pass: 1 files', r.stdout)
        with open(self.alt, encoding='utf-8') as f:
            self.assertIn('Off\tcall\tRun\ta.cpp:4:3', f.read())
        with open(os.path.join(self.tmp, '.index', 'index.tsv.recipe.json'), encoding='utf-8') as f:
            self.assertTrue(json.load(f)['alt'])

    def test_no_alt(self):
        r = self.index('-NoAlt')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('alt pass', r.stdout)
        self.assertFalse(os.path.exists(self.alt))
        with open(os.path.join(self.tmp, '.index', 'index.tsv.recipe.json'), encoding='utf-8') as f:
            self.assertFalse(json.load(f)['alt'])

    def test_no_alt_removes_the_previous_alt_rows(self):
        # -NoAlt で作り直したら、前の差分は消す(今の索引と行番号が合わない古い行を混ぜない)
        self.assertEqual(self.index().returncode, 0)
        self.assertTrue(os.path.exists(self.alt))
        r = self.index('-NoAlt')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.alt))
        self.assertFalse(os.path.exists(self.alt[:-len('.tsv')] + '.json'))


if __name__ == '__main__':
    unittest.main()
