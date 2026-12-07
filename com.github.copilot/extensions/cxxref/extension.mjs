// cxxref の Copilot CLI 拡張。モデルは呼ばない(スクリプトを裏で動かし、結果をセッションに出すだけ)。
//
// /cxxref-index [full] [ルート]
//                         作業中のリポジトリの索引を作る。ltidx.exe が無いか、取ってきたものの版がプラグインと違えば、
//                         先に scripts\get-ltidx.ps1 で取ってくる(取り直せなければ、そう言って手元のもので続ける)。
//                         索引がすでにあれば、変わった TU だけを作り直す(-Update)。full を付けると最初から作り直す。
//                         ltidx の出力の形式が変わった版に替わったときは、-Update でも全 TU を作り直す。裏で動かし、終わったらそう出す。
//                         走っている間は、進み具合(compile_commands.json の用意・解析した TU の数・索引の仕上げ・
//                         差分パスで解析したファイルの数)をときどき出す。
//                         ルートを省くと、作業フォルダから親へさかのぼって .index のあるフォルダ、無ければ作業フォルダ。
//                         compile_commands.json の作り元(.slnx など)の候補が複数あれば、ダイアログで選ばせる。
//                         選んだものは作り方の記録に残り、次からは聞かない。
// /cxxref-enable off|status [local|project] [ルート]
//                         0.5.9 までに足した使い方の指示を消す(scripts\setup-instructions.ps1)。off は省くと両方から消す。
//                         引数なしは今の状態を出す。ルートを省くと、作業フォルダの git のルート、無ければ作業フォルダ。
//                         on は断る(指示は MCP サーバーのツールを呼ばせるもので、0.5.10 からのプラグインには MCP サーバーが無い。
//                         手で MCP サーバーを登録した人は scripts\setup-instructions.bat で足す)。
//
// 起動したときは、索引のあるリポジトリで、セッションの始めの確かめ(mcp\autoupdate.py --session。索引の後に変わったソースが
// あれば裏で作り直す)を始め、その始まりと終わりをタイムラインに出す(下の sessionUpdate)。
//
// 拡張は Copilot CLI の実験的機能で、実験的機能(/settings experimental on か --experimental)か、機能フラグ
// EXTENSIONS が有効なときだけ読み込まれる。
// SDK は、ホストの版で名前が違う(lib.mjs の SDK_NAMES)ので、静的な import にせず、名前を順に試して読む。
import { spawn } from "node:child_process";
import { closeSync, existsSync, mkdirSync, openSync, readFileSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { ENABLE_ON_GONE, enableRoot, findLtidx, indexedRoot, joinOptions, lastCwd, loadSdk, makeNotifier, parseEnableArgs, parseIndexArgs, parseProgress, pluginRoot, progressNote, projectChoices, savedProject, sessionNotes, statusHint, targetRoot } from "./lib.mjs";

const { joinSession } = await loadSdk((name) => import(name));

function run(script, args, log) {
  return new Promise((done) => {
    const fd = openSync(log, "a");
    const p = spawn("pwsh", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, ...args], {
      stdio: ["ignore", fd, fd],
      windowsHide: true,
    });
    p.on("error", (err) => { closeSync(fd); done({ code: null, error: err }); });
    p.on("exit", (code) => { closeSync(fd); done({ code }); });
  });
}

// 出力を受け取る版(setup-instructions.ps1 はパイプには UTF-8 で出す)
function runText(script, args) {
  return new Promise((done) => {
    const p = spawn("pwsh", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, ...args], {
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
    });
    let out = "";
    p.stdout.setEncoding("utf8");
    p.stderr.setEncoding("utf8");
    p.stdout.on("data", (s) => { out += s; });
    p.stderr.on("data", (s) => { out += s; });
    p.on("error", (err) => done({ code: null, error: err, out }));
    p.on("close", (code) => done({ code, out }));
  });
}

// 終わり方の説明(pwsh を起動できなかったときは、その理由)
const why = (r) => (r.error ? `pwsh を起動できません(PowerShell 7 が要ります): ${r.error.message}` : `終了コード ${r.code}`);

let running = null; // 走っている索引づくり(同時に 1 つだけ)

// 利用者に見せる文は tell、進み具合は say で出す。GitHub Copilot app は session.log の info と warning を表示しない
// (error だけ出る)ので、アプリで動いているときは tell の文をダイアログにも出す(lib.mjs の makeNotifier。
// CXXREF_DISPLAY で切り替えられる)。session は下の joinSession で決まり、コマンドが呼ばれるのはその後
const { tell, say, note, settled } = makeNotifier(() => session, process.env);

// compile_commands.json の作り元(index-project.ps1 の -Project)。{ project }(""なら index-project に探させる)か、
// やめるときは { stop: true }。候補が複数あれば、CLI のダイアログで選ばせる(モデルは呼ばない)。
// 前に選んだもの(作り方の記録)があれば、聞かずにそれを使う
async function chooseProject(plugin, root) {
  if (existsSync(join(root, "compile_commands.json"))) return { project: "" };
  const saved = savedProject(root);
  if (saved) return { project: saved };
  const r = await runText(join(plugin, "scripts", "make-cdb.ps1"), ["-Root", root, "-ListProjects"]);
  if (r.code !== 0) return { project: "" };  // 探せなかったわけは、index-project のログに出る
  const choices = projectChoices(root, r.out);
  if (choices.length <= 1) return { project: "" };
  const labels = choices.map((c) => c.label);
  if (!session.capabilities?.ui?.elicitation) {
    const cmd = `pwsh -File "${join(plugin, "scripts", "index-project.ps1")}" -Root "${root}" -Project "${choices[0].path}"`;
    await tell(`cxxref: compile_commands.json の作り元の候補が複数あり、この CLI では選ぶダイアログを出せません: ${labels.join(", ")}\n` +
      `ターミナルで -Project を付けて作ってください(次からは /cxxref-index がそれを使います)。例: ${cmd}`, "error");
    return { stop: true };
  }
  await settled();  // 前のコマンドの結果のダイアログが開いていれば、閉じてから選ばせる(ダイアログを重ねない)
  const picked = await session.ui.select(`cxxref: 索引を作る元を選んでください(${root})`, labels);
  if (picked == null) {
    await tell("cxxref: 索引づくりをやめました");
    return { stop: true };
  }
  return { project: choices.find((c) => c.label === picked).path };
}

// t1 より後に書かれたファイルの中身。無い・前の実行のもの・読めなければ null
function freshText(path, t1) {
  try {
    return statSync(path).mtimeMs >= t1 ? readFileSync(path, "utf8") : null;
  } catch {
    return null;
  }
}

// index-project を走らせている間、ltidx のログ(.index\index.log)と差分パスの進み具合(.index\index.tsv.alt.progress)を
// 数秒おきに見て、進み具合を画面に出す。前の実行のものは見ない(どちらも始まると書き直される)。
// 出すかどうかは progressNote が決める(段階が変わったとき・1 割進んだときなど)。止める関数を返す
function watchProgress(dir, t1) {
  let state = {};
  const tick = () => {
    let snap = { phase: "cdb" };  // どちらもまだ(compile_commands.json を用意している)
    const alt = freshText(join(dir, "index.tsv.alt.progress"), t1);
    const lt = alt === null ? freshText(join(dir, "index.log"), t1) : null;
    if (alt !== null) {
      snap = { phase: "alt", ...parseProgress(alt) };  // 数が無ければ、対象を選んでいる
    } else if (lt !== null) {
      const p = parseProgress(lt);
      if (!p) {
        // ltidx は始まったが、まだ 1 つも終わっていない。終わりの行があれば、解析する TU が無かった(-Update で変わったものが無い)
        if (!/^TU \d+\/\d+ ok/m.test(lt)) return;
        snap = { phase: "finish" };
      } else {
        snap = p.done >= p.total ? { phase: "finish" } : { phase: "tu", ...p };
      }
    }
    const now = Date.now();
    const r = progressNote(state, snap, now, Math.round((now - t1) / 1000));
    state = r.state;
    if (r.note) say(r.note).catch(() => { });
  };
  const timer = setInterval(tick, 3000);
  return () => clearInterval(timer);
}

async function indexCommand(ctx) {
  // await の前に印を付ける(続けて呼ばれても、2 つ目は始めない)
  if (running) {
    await tell(`cxxref: 索引を作っている途中です(${running})。終わるまで待ってください`, "warning");
    return;
  }
  running = "準備中";
  try {
    const plugin = pluginRoot(dirname(fileURLToPath(import.meta.url)));
    const cwd = lastCwd(await session.getEvents()) || process.cwd();
    const ia = parseIndexArgs(ctx.args);
    const t = targetRoot(ia.root, cwd);
    if (t.error) {
      await tell(`cxxref: ${t.error}`, "error");
      return;
    }
    const root = t.root;
    running = root;
    // ltidx を取ってくる前に選ばせる(やめたときに、取ってくる手間をかけない)
    const pick = await chooseProject(plugin, root);
    if (pick.stop) return;
    const t0 = Date.now();
    let lt = findLtidx(plugin);
    if (lt.error) {
      await tell(`cxxref: ${lt.error}(LTIDX を直すか消してください)`, "error");
      return;
    }
    if (!lt.path || lt.stale) {
      // 取ってくる前は、ルートに .index を作らない(失敗したときに空の .index が残ると、そこが索引のルートと見なされる)
      const log = join(tmpdir(), "cxxref-get-ltidx.log");
      const old = lt.path ? lt : null;
      await tell(old
        ? `cxxref: 手元の ltidx(版 ${old.stale.have})がプラグイン(版 ${old.stale.want})と違うので、取り直します(scripts\\get-ltidx.ps1)`
        : "cxxref: ltidx.exe が無いので、先にリリースから取ってきます(scripts\\get-ltidx.ps1)");
      const r = await run(join(plugin, "scripts", "get-ltidx.ps1"), [], log);
      lt = findLtidx(plugin);
      if (r.code !== 0 || !lt.path) {
        if (!old) {
          await tell(`cxxref: ltidx を取ってこられませんでした(${why(r)})。ログ: ${log}`, "error");
          return;
        }
        // 取り直せなくても(ltidx を使っている最中・その版のリリースが無いなど)、手元のもので続ける
        lt = old;
        await tell(`cxxref: ltidx を取り直せなかったので、手元のもの(版 ${old.stale.have})で続けます(${why(r)})。ログ: ${log}`, "warning");
      }
    }
    const dir = join(root, ".index");
    mkdirSync(dir, { recursive: true });
    const log = join(dir, "cxxref-index.log");
    const had = existsSync(join(dir, "index.tsv.deps.tsv"));
    const update = had && !ia.full;  // 前回の索引があれば、変わった TU だけ(full なら最初から)
    const what = update ? "作り直し(変わった TU だけ)" : had ? "最初から作り直し" : "作り";
    await tell(`cxxref: 索引を${what}始めました(${root})。裏で動かすので、作業を続けてかまいません。ログ: ${log}`);
    // index-project.ps1 は、索引ができたら 0、できなければ 2 で終える(ltidx の失敗や異常終了も 2)。
    // 自動の作り直しが動いていて update.lock を取れなければ 3
    const args = ["-Root", root, ...(pick.project ? ["-Project", pick.project] : []), ...(update ? ["-Update"] : [])];
    const stop = watchProgress(dir, Date.now());
    const r = await run(join(plugin, "scripts", "index-project.ps1"), args, log).finally(stop);
    const sec = Math.round((Date.now() - t0) / 1000);
    if (r.code === 0) {
      await tell(`cxxref: 索引ができました(${sec} 秒、${dir})。以後は skill の cxxref(「どこで使われているか」の問い)がこの索引を使い、コードを変えても自動で作り直します`);
    } else if (r.code === 3) {  // index-project.ps1 が update.lock を取れなかった(自動の作り直しが同じ索引に書いている)
      await tell("cxxref: 索引の自動の作り直しが裏で動いているので、始めませんでした。「作り直しが終わりました」の知らせを見てから、もう一度打ってください", "warning");
    } else {
      await tell(`cxxref: 索引づくりに失敗しました(${why(r)}、${sec} 秒)。ログ: ${log}`, "error");
    }
  } finally {
    running = null;
  }
}

async function enableCommand(ctx) {
  const a = parseEnableArgs(ctx.args);
  if (a.error) {
    await tell(`cxxref: ${a.error}`, "error");
    return;
  }
  if (a.action === "Add") {
    await tell(`cxxref: ${ENABLE_ON_GONE}`, "error");
    return;
  }
  const plugin = pluginRoot(dirname(fileURLToPath(import.meta.url)));
  const cwd = lastCwd(await session.getEvents()) || process.cwd();
  const t = enableRoot(a.root, cwd);
  if (t.error) {
    await tell(`cxxref: ${t.error}`, "error");
    return;
  }
  const args = ["-Root", t.root, "-Action", a.action, ...(a.scope ? ["-Scope", a.scope] : [])];
  const r = await runText(join(plugin, "scripts", "setup-instructions.ps1"), args);
  const out = r.out.trim();
  if (r.code !== 0) {
    await tell(`cxxref: 指示を${a.action === "Remove" ? "消せ" : "変えられ"}ませんでした(${why(r)})${out ? `\n${out}` : ""}`, "error");
    return;
  }
  // 指示はセッションの始めに読まれる(今のセッションの途中から効くかは確かめていない)。変えたときだけ添える
  const changed = /(足し|差し替え|消し)ました/.test(out);
  const hint = a.action === "Status" ? statusHint(out) : "";
  const note = changed ? "\n新しいセッションから効きます(copilot instruction list で確かめられます)" : hint ? `\n${hint}` : "";
  await tell(`cxxref: ${out}${note}`);
}

const session = await joinSession(joinOptions([
    {
      // 拡張のコマンドには引数のヒントを付けられないので、説明文の先頭に引数を書く
      name: "cxxref-index",
      description: "[full] [ルート] — C++ の参照索引(cxxref)を作る・変わった分を作り直す。full で最初から作り直す。裏で動かす(モデルは呼ばない)",
      handler: (ctx) => {
        indexCommand(ctx).catch((err) => tell(`cxxref: ${err?.message ?? err}`, "error"));
      },
    },
    {
      name: "cxxref-enable",
      description: "off|status [local|project] [ルート] — 0.5.9 までに足した使い方の指示を消す・状態を出す。今のプラグインでは指示は要らない(モデルは呼ばない)",
      handler: (ctx) => {
        enableCommand(ctx).catch((err) => tell(`cxxref: ${err?.message ?? err}`, "error"));
      },
    },
]));

// セッションの始めの確かめ。索引の後に変わったソースがあれば、裏で作り直しておく(mcp\autoupdate.py の session)。
// hook(sessionStart)も同じものを始めるが、Copilot CLI の対話の画面は、その hook を起動したときでなく最初の依頼を送ったときに
// 動かす【context-foundation の実測: 1.0.122】。そこで拡張は、起動したときに自分でも始める。同時には 1 つしか走らず、
// 少し前に済んでいれば、後から来た方は歩かない(session.lock と RECENT_SECONDS)。
// 結果(.index\session.json)を数秒おきに見て、作り直しの始まりと終わりをタイムラインに出す(アプリではダイアログにしない)
const started = Date.now();
async function sessionUpdate() {
  // 切ってあれば、始めないし見回りもしない(リポジトリに置かれた session.json を出さない)
  if (process.env.CRI_AUTO_UPDATE === "0" || process.env.CRI_SESSION_UPDATE === "0") return;
  const cwd = lastCwd(await session.getEvents()) || process.cwd();
  const root = indexedRoot(cwd);
  if (!root) return;
  const plugin = pluginRoot(dirname(fileURLToPath(import.meta.url)));
  // 切り離し方(窓を作らない・ジョブから外す・優先度・作業フォルダ)は hook の start_update に任せる。python が無ければ黙る
  const p = spawn("python", ["-I", join(plugin, "scripts", "cxxref_hook.py"), "start-update", root],
    { stdio: "ignore", windowsHide: true, cwd: tmpdir() });
  p.on("error", () => { });
  p.unref();
  const dir = join(root, ".index");
  const seen = new Set();
  const tick = () => {
    let st = null;
    try { st = JSON.parse(readFileSync(join(dir, "session.json"), "utf8")); } catch { return; }
    for (const n of sessionNotes(st, seen, started, dir)) note(n.text, n.level).catch(() => { });
  };
  setInterval(tick, 3000).unref?.();
}
sessionUpdate().catch(() => { });
