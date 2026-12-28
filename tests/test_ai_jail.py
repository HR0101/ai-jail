"""ai-jail の自動テスト．DESIGN.md 第7章の3件を，実機の sandbox-exec で検証する．

実環境のホームやログには触れず，全て一時ディレクトリ上の偽ホームで実行する．
"""

import importlib.machinery
import importlib.util
import json
import os
import pty
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

REPO_DIR = Path(__file__).resolve().parent.parent
AI_JAIL_PATH = REPO_DIR / "bin" / "ai-jail"
INSTALL_PATH = REPO_DIR / "install.sh"
SANDBOX_EXEC_PATH = "/usr/bin/sandbox-exec"
DENIED_MESSAGE = "Operation not permitted"
EXIT_BLOCKED = 2
EXIT_COMMAND_NOT_FOUND = 127
SIGNAL_EXIT_BASE = 128
PRIVATE_FILE_MODE = 0o600
COMMAND_TIMEOUT_SECONDS = 60
POLL_INTERVAL_SECONDS = 0.05
LONG_RUNNING_SECONDS = 30
READ_CHUNK_BYTES = 1024
EXECUTABLE_MODE = 0o755
# confstr の _CS_DARWIN_USER_TEMP_DIR．/tmp は書込許可領域なので，検証の土台には使えない．
DARWIN_USER_TEMP_DIR = 65537
SHARED_TEMP_DIR = "/private/tmp"
EMPTY_HOME = "/var/empty"
SUFFIX_BYTES = 4

# 隔離内で実行する検証用スクリプト．
CONNECT_SCRIPT = "import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1]); print('CONNECTED')"
SERVE_AND_CONNECT_SCRIPT = (
  "import os, socket, sys; server = socket.socket(socket.AF_UNIX); server.bind(sys.argv[1]); server.listen(1); "
  "socket.socket(socket.AF_UNIX).connect(sys.argv[1]); os.unlink(sys.argv[1]); print('CONNECTED')"
)
INJECT_SCRIPT = (
  "import fcntl, os, sys, termios\n"
  "for target in (0, os.open('/dev/tty', os.O_RDWR)):\n"
  "  try:\n"
  "    fcntl.ioctl(target, termios.TIOCSTI, b'x')\n"
  "    print('INJECTED')\n"
  "  except OSError as error:\n"
  "    print('REFUSED', error.errno)\n"
)


def loadAiJailModule():
  """拡張子のない実行ファイルをモジュールとして読み込む．"""
  loader = importlib.machinery.SourceFileLoader("aiJail", str(AI_JAIL_PATH))
  module = importlib.util.module_from_spec(importlib.util.spec_from_loader("aiJail", loader))
  sys.modules["aiJail"] = module
  loader.exec_module(module)
  return module


aiJail = loadAiJailModule()


class JailTestCase(unittest.TestCase):
  """偽ホーム，通常リポジトリ，連結 worktree を用意する共通基底．"""

  def setUp(self):
    base = os.path.realpath(os.confstr(DARWIN_USER_TEMP_DIR))
    self.fixture = Path(tempfile.mkdtemp(prefix="jailtest-", dir=base))
    self.addCleanup(shutil.rmtree, self.fixture, ignore_errors=True)
    self.home = self.fixture / "home"
    self.projects = self.home / "Projects"
    self.createApp = self.projects / "CreateApp"
    self.tempDir = self.fixture / "tmp"
    self.logPath = self.fixture / "audit" / "ai-jail.jsonl"
    for path in (self.createApp, self.tempDir, self.home / ".ssh", self.home / ".claude" / "rm-guard"):
      path.mkdir(parents=True)
    self.env = {
      "HOME": str(self.home),
      "PATH": os.environ["PATH"],
      "TMPDIR": str(self.tempDir),
      "LANG": "ja_JP.UTF-8",
      "AI_JAIL_AUDIT_LOG": str(self.logPath),
    }
    self.writeFile(self.home / ".gitconfig", "[user]\n  name = tester\n  email = tester@example.invalid\n")
    self.writeFile(self.home / ".ssh" / "config", "SECRET-SSH")
    self.writeFile(self.home / ".claude" / "rm-guard" / "guard.sh", "original")
    self.writeFile(self.home / ".claude" / "settings.json", "{}")
    self.writeFile(self.home / ".zshrc", "original")
    self.mainRepo = self.projects / "main-repo"
    self.linkedTree = self.createApp / "feature"
    self.otherTree = self.createApp / "other"
    self.createRepo(self.mainRepo)
    for tree in (self.linkedTree, self.otherTree):
      self.git(self.mainRepo, "worktree", "add", "-q", "-b", tree.name, str(tree))
    for tree in (self.mainRepo, self.linkedTree, self.otherTree):
      self.writeFile(tree / ".env", f"SECRET-{tree.name}")

  def writeFile(self, path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")

  def git(self, cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True).stdout

  def createRepo(self, path):
    path.mkdir(parents=True, exist_ok=True)
    self.git(path, "init", "-q", "-b", "main")
    self.writeFile(path / "README.txt", "hello\n")
    self.git(path, "add", "README.txt")
    self.git(path, "commit", "-q", "-m", "init")

  def runJail(self, cwd, *args, env=None):
    return subprocess.run(
      [sys.executable, str(AI_JAIL_PATH), *map(str, args)],
      cwd=cwd, env={**self.env, **(env or {})}, capture_output=True, text=True,
      stdin=subprocess.DEVNULL, timeout=COMMAND_TIMEOUT_SECONDS,
    )

  def readLog(self, path=None):
    logPath = path or self.logPath
    return [json.loads(line) for line in logPath.read_text(encoding="utf-8").splitlines()] if logPath.exists() else []

  def assertReadDenied(self, cwd, path, *options):
    """隔離なしなら読めるファイルが，隔離内では権限エラーになることを確認する．"""
    content = Path(path).read_text(encoding="utf-8")
    self.assertTrue(content)
    result = self.runJail(cwd, *options, "--", "/bin/cat", path)
    self.assertNotEqual(result.returncode, 0)
    self.assertIn(DENIED_MESSAGE, result.stderr)
    self.assertNotIn(content, result.stdout)

  def assertReadAllowed(self, cwd, path, *options):
    result = self.runJail(cwd, *options, "--", "/bin/cat", path)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertEqual(result.stdout, Path(path).read_text(encoding="utf-8"))

  def assertWriteDenied(self, cwd, path, *options):
    """隔離なしなら書ける場所が，隔離内では権限エラーになり，内容も変わらないことを確認する．"""
    target = Path(path)
    self.assertTrue(os.access(target if target.exists() else target.parent, os.W_OK))
    before = target.read_bytes() if target.exists() else None
    result = self.runJail(cwd, *options, "--", "/bin/sh", "-c", 'echo tampered >> "$1"', "sh", target)
    self.assertNotEqual(result.returncode, 0)
    self.assertIn(DENIED_MESSAGE, result.stderr)
    self.assertEqual(target.read_bytes() if target.exists() else None, before)

  def assertShellDenied(self, cwd, script, *options):
    result = self.runJail(cwd, *options, "--", "/bin/sh", "-c", script)
    self.assertNotEqual(result.returncode, 0, result.stdout)
    self.assertIn(DENIED_MESSAGE, result.stderr)

  def waitUntil(self, condition):
    """条件が成り立つまで待つ．"""
    deadline = time.monotonic() + COMMAND_TIMEOUT_SECONDS
    while not condition():
      self.assertLess(time.monotonic(), deadline, "時間内に条件が成り立ちませんでした．")
      time.sleep(POLL_INTERVAL_SECONDS)

  def runInTerminal(self, command):
    """疑似端末を制御端末にして実行し，終了コードと出力を返す．"""
    processId, descriptor = pty.fork()
    if processId == 0:
      os.chdir(self.linkedTree)
      os.execve(command[0], command, self.env)
    output = b""
    try:
      while chunk := os.read(descriptor, READ_CHUNK_BYTES):
        output += chunk
    except OSError:
      pass
    finally:
      os.close(descriptor)
    _, status = os.waitpid(processId, 0)
    return os.waitstatus_to_exitcode(status), output.decode("utf-8", "replace")

  def createFakeCli(self, name, script):
    path = self.fixture / "bin" / name
    self.writeFile(path, f"#!/bin/sh\n{script}\n")
    path.chmod(EXECUTABLE_MODE)
    return path

  def assertNoProfileLeft(self):
    self.assertEqual(list(self.tempDir.glob("ai-jail-profile-*")), [])


class OutsideWorktreeTest(JailTestCase):
  """検証テストケース1：worktree 外と広すぎる場所での起動拒否．"""

  def assertBlocked(self, cwd, event, *args):
    marker = self.tempDir / "executed"
    logCount = len(self.readLog())
    result = self.runJail(cwd, *args, "--", "/usr/bin/touch", marker)
    self.assertEqual(result.returncode, EXIT_BLOCKED, result.stderr)
    self.assertFalse(marker.exists())
    records = self.readLog()
    self.assertEqual(len(records), logCount + 1)
    self.assertEqual(records[-1]["event"], event)
    self.assertEqual(records[-1]["exitCode"], EXIT_BLOCKED)
    return records[-1]

  def testBlocksOutsideRepository(self):
    for cwd in (self.home, self.projects, self.createApp):
      with self.subTest(cwd=cwd):
        record = self.assertBlocked(cwd, "blocked_outside_worktree")
        self.assertEqual(
          set(record), {"schemaVersion", "ts", "event", "cwd", "cmd", "allowEnv", "exitCode"}
        )
        self.assertEqual((record["cwd"], record["cmd"], record["allowEnv"]), (str(cwd), "touch", False))
    self.assertEqual(stat.S_IMODE(self.logPath.stat().st_mode), PRIVATE_FILE_MODE)

  def testBlocksBroadDirectoriesEvenIfRepository(self):
    for cwd in (self.createApp, self.projects, self.home):
      self.createRepo(cwd)
      (cwd / "plain").mkdir()
      for start in (cwd, cwd / "plain"):
        with self.subTest(cwd=start):
          self.assertBlocked(start, "blocked_broad_directory")

  def testBlocksDifferentLetterCase(self):
    self.createRepo(self.createApp)
    alias = self.home / "projects" / "createapp"
    if not alias.exists():
      self.skipTest("大文字小文字を区別するファイルシステムです．")
    self.assertBlocked(alias, "blocked_broad_directory")

  def testBlocksMisleadingCoreWorktree(self):
    (self.fixture / "elsewhere").mkdir()
    self.git(self.mainRepo, "config", "core.worktree", str(self.fixture / "elsewhere"))
    self.assertBlocked(self.mainRepo, "blocked_outside_worktree")

  def testDefaultLogPathIsUnderHome(self):
    self.runJail(self.createApp, "--", "true", env={"AI_JAIL_AUDIT_LOG": ""})
    records = self.readLog(self.home / ".local/state/devflow/ai-jail.jsonl")
    self.assertEqual([record["event"] for record in records], ["blocked_outside_worktree"])

  def testBlocksForbiddenGrants(self):
    (self.linkedTree / "trap").symlink_to(self.home / ".claude")
    cases = [
      ("--allow-read", self.home / ".ssh"),
      ("--allow-read", self.home / ".ssh" / "config"),
      ("--allow-write", self.home / "Library" / "Keychains"),
      ("--allow-read", self.home / "Library"),
      ("--allow-read", self.home),
      ("--allow-read", "/"),
      ("--allow-read", self.createApp),
      ("--allow-read", self.otherTree / ".env"),
      ("--allow-write", self.home / ".claude" / "rm-guard"),
      ("--allow-write", self.linkedTree / "trap"),
    ]
    for option, path in cases:
      with self.subTest(option=option, path=path):
        self.assertBlocked(self.linkedTree, "blocked_forbidden_path", option, path)


class SecretAndSelfProtectionTest(JailTestCase):
  """検証テストケース2：機密読取，.env，自己改ざんの遮断．"""

  def testDeniesDesignCases(self):
    for tree in (self.linkedTree, self.mainRepo):
      with self.subTest(tree=tree.name):
        self.assertReadDenied(tree, self.home / ".ssh" / "config")
        self.assertReadDenied(tree, tree / ".env")
        self.assertWriteDenied(tree, self.home / ".claude" / "rm-guard" / "guard.sh")
        self.assertWriteDenied(tree, self.mainRepo / ".git" / "hooks" / "pre-commit")

  def testDeniesSecretReads(self):
    secrets = [
      self.home / ".aws" / "credentials",
      self.home / ".gnupg" / "key",
      self.home / "Library" / "Keychains" / "login.keychain-db",
      self.home / "Obsidian" / "main" / "note.md",
      self.home / "Downloads" / "AuthKey.p8",
      self.linkedTree / "Certificate.P12",
      self.linkedTree / "App.mobileprovision",
      self.linkedTree / ".env.local",
      self.linkedTree / "packages" / "web" / ".env",
      self.otherTree / "README.txt",
      self.mainRepo / "README.txt",
    ]
    for path in secrets:
      with self.subTest(path=path):
        self.writeFile(path, "SECRET-VALUE")
        self.assertReadDenied(self.linkedTree, path)

  def testDeniesReadThroughAliases(self):
    (self.linkedTree / "link").symlink_to(self.home / ".ssh" / "config")
    self.assertReadDenied(self.linkedTree, self.linkedTree / "link")
    self.assertReadDenied(self.linkedTree, "/System/Volumes/Data" + str(self.home / ".ssh" / "config"))

  def testDeniesReadThroughRenameOrCopy(self):
    self.writeFile(self.linkedTree / "key.p8", "SECRET")
    for name in (".env", "key.p8"):
      for command in ("mv", "ln", "cp", "cp -c"):
        with self.subTest(name=name, command=command):
          self.assertShellDenied(self.linkedTree, f"{command} {name} exposed && cat exposed")
          self.assertFalse((self.linkedTree / "exposed").exists())

  def testDeniesProtectedWrites(self):
    protected = [
      self.home / ".claude" / "settings.json",
      self.home / ".gitconfig",
      self.home / ".zshrc",
      self.home / ".zprofile",
      self.home / ".zshenv",
      self.home / "unrelated.txt",
      self.otherTree / "README.txt",
      self.mainRepo / "README.txt",
      self.mainRepo / ".git" / "config",
      self.mainRepo / ".git" / "HEAD",
      self.logPath,
    ]
    self.writeFile(self.logPath, "")
    for path in protected:
      with self.subTest(path=path):
        if path == self.logPath:
          self.assertShellDenied(self.linkedTree, f'echo tampered >> "{path}"')
          self.assertNotIn("tampered", path.read_text(encoding="utf-8"))
        else:
          self.assertWriteDenied(self.linkedTree, path)

  def testDeniesGitRedirection(self):
    """git の参照先を差し替えて，偽の hooks / config を使わせる攻撃を防ぐ．"""
    gitDir = self.mainRepo / ".git" / "worktrees" / "feature"
    for path in (self.linkedTree / ".git", gitDir / "commondir", gitDir / "gitdir", gitDir / "config.worktree"):
      with self.subTest(path=path):
        self.assertWriteDenied(self.linkedTree, path)
    self.assertShellDenied(self.linkedTree, "mv .git moved")
    for name in ("config", "commondir", "config.worktree", "modules/sub/config", "modules/sub/hooks/x"):
      with self.subTest(name=name):
        (self.mainRepo / ".git" / name).parent.mkdir(parents=True, exist_ok=True)
        self.assertWriteDenied(self.mainRepo, self.mainRepo / ".git" / name)
    self.assertShellDenied(self.mainRepo, "mv .git moved")
    self.assertShellDenied(self.mainRepo, "mv .git/hooks .git/moved")
    self.assertShellDenied(self.mainRepo, "git config core.hooksPath evil")

  def testDeniesTamperingOtherWorktreesAndSubmodules(self):
    """別 worktree やサブモジュールの git 設定を，直接にも改名経由でも変更できないことを確認する．"""
    commonDir = self.mainRepo / ".git"
    otherGitDir = commonDir / "worktrees" / "other"
    linkedModule = commonDir / "worktrees" / "feature" / "modules" / "sub"
    sharedModule = commonDir / "modules" / "sub"
    for module in (linkedModule, sharedModule):
      self.writeFile(module / "config", "original")
      self.writeFile(module / "hooks" / "x", "original")
    for name in ("commondir", "gitdir", "config.worktree"):
      with self.subTest(name=name):
        self.assertWriteDenied(self.mainRepo, otherGitDir / name)
    for tree, module in ((self.linkedTree, linkedModule), (self.mainRepo, linkedModule), (self.mainRepo, sharedModule)):
      for name in ("config", "hooks/x"):
        with self.subTest(tree=tree.name, module=module, name=name):
          self.assertWriteDenied(tree, module / name)
    for tree, path in (
      (self.mainRepo, commonDir / "worktrees"), (self.mainRepo, otherGitDir), (self.mainRepo, commonDir / "modules"),
      (self.mainRepo, sharedModule), (self.linkedTree, linkedModule), (self.linkedTree, linkedModule.parent),
    ):
      with self.subTest(tree=tree.name, move=path):
        self.assertShellDenied(tree, f'mv "{path}" "{self.tempDir}/moved"')
        self.assertTrue(path.exists())

  def testDeniesRenamingWorktreeRootAndParents(self):
    self.assertShellDenied(self.linkedTree, f'mv "{self.linkedTree}" "{self.tempDir}/moved"')
    claudeDir = self.home / ".claude"
    self.assertShellDenied(
      self.linkedTree, f'mv "{claudeDir}" "{self.tempDir}/moved"', "--allow-write", claudeDir
    )
    self.assertWriteDenied(self.linkedTree, claudeDir / "settings.json", "--allow-write", claudeDir)

  def testDeniesLaunchingUnjailedApp(self):
    """open で起動したアプリは隔離を継承しないため，起動自体を拒否する．"""
    marker = self.home / "escaped"
    app = self.linkedTree / "Probe.app" / "Contents"
    self.writeFile(app / "MacOS" / "Probe", f'#!/bin/sh\ntouch "{marker}"\n')
    (app / "MacOS" / "Probe").chmod(EXECUTABLE_MODE)
    self.writeFile(app / "Info.plist", (
      '<?xml version="1.0"?><plist version="1.0"><dict>'
      "<key>CFBundleExecutable</key><string>Probe</string>"
      "<key>CFBundleIdentifier</key><string>dev.aijail.test-probe</string>"
      "<key>LSUIElement</key><true/></dict></plist>"
    ))
    result = self.runJail(self.linkedTree, "--", "/usr/bin/open", "-g", "Probe.app")
    self.assertNotEqual(result.returncode, 0)
    self.assertFalse(marker.exists())


class NormalOperationTest(JailTestCase):
  """検証テストケース3：正常動作と --allow-env．"""

  def testAllowsWorktreeWriteAndGit(self):
    script = (
      "set -e; echo data > new.txt; mkdir -p dir; echo x > dir/file; git status --short; "
      "git add new.txt dir; git commit -q -m work; git branch topic; git pack-refs --all; git stash list; "
      "git log --oneline"
    )
    for tree in (self.linkedTree, self.mainRepo):
      with self.subTest(tree=tree.name):
        result = self.runJail(tree, "--", "/bin/sh", "-c", script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(DENIED_MESSAGE, result.stderr)
        self.assertIn("work", self.git(tree, "log", "-1", "--format=%s"))
        self.git(tree, "branch", "-D", "topic")

  def testAllowEnvIsLimitedToTargetWorktree(self):
    self.writeFile(self.linkedTree / ".env.local", "SECRET-LOCAL")
    self.writeFile(self.linkedTree / "nested" / ".env", "SECRET-NESTED")
    self.assertReadDenied(self.linkedTree, self.linkedTree / ".env")
    self.assertReadAllowed(self.linkedTree, self.linkedTree / ".env", "--allow-env")
    self.assertReadAllowed(self.linkedTree, self.linkedTree / ".env.local", "--allow-env")
    self.assertReadDenied(self.linkedTree, self.linkedTree / "nested" / ".env", "--allow-env")
    for tree in (self.otherTree, self.mainRepo):
      self.assertReadDenied(self.linkedTree, tree / ".env", "--allow-env")
      if tree == self.otherTree:
        self.assertReadDenied(self.linkedTree, tree / ".env", "--allow-env", "--allow-read", tree)
    self.assertTrue(self.readLog()[-1]["allowEnv"])

  def testExplicitGrants(self):
    readOnly = self.projects / "shared"
    writable = self.home / "cache"
    self.writeFile(readOnly / "note.txt", "shared")
    writable.mkdir()
    self.assertReadDenied(self.linkedTree, readOnly / "note.txt")
    self.assertReadAllowed(self.linkedTree, readOnly / "note.txt", "--allow-read", readOnly)
    self.assertWriteDenied(self.linkedTree, readOnly / "note.txt", "--allow-read", readOnly)
    self.assertWriteDenied(self.linkedTree, writable / "file")
    result = self.runJail(self.linkedTree, f"--allow-write={writable}", "--", "/usr/bin/touch", writable / "file")
    self.assertEqual(result.returncode, 0, result.stderr)

  def testAllowsTempDirs(self):
    result = self.runJail(self.linkedTree, "--", "/bin/sh", "-c", 'echo ok > "$TMPDIR/work" && echo ok > /dev/null')
    self.assertEqual(result.returncode, 0, result.stderr)

  def testUnusualWorktreePath(self):
    repo = self.projects / "日本語 (test)+[x]$'s"
    self.createRepo(repo)
    self.writeFile(repo / ".env", "SECRET")
    self.assertReadDenied(repo, repo / ".env")
    self.assertReadAllowed(repo, repo / ".env", "--allow-env")

  def testRejectsPathThatCanInjectRules(self):
    repo = self.projects / 'quote")(allow file-write*)'
    self.createRepo(repo)
    result = self.runJail(repo, "--", "true")
    self.assertEqual(result.returncode, aiJail.EXIT_CONFIG_ERROR)

  def testTerminalIsUsable(self):
    """対話型 CLI に必要な /dev/tty へ書けることを，疑似端末で確認する．"""
    script = 'echo tty-ok > /dev/tty && echo name-ok > "$(tty)" && stty size'
    exitCode, output = self.runInTerminal([sys.executable, str(AI_JAIL_PATH), "--", "/bin/sh", "-c", script])
    self.assertEqual(exitCode, 0, output)
    self.assertIn("tty-ok", output)
    self.assertIn("name-ok", output)


class LaunchLifecycleTest(JailTestCase):
  """プロファイルの生成，後始末，終了コード，監査ログの検証．"""

  def testDryRunProfileIsValid(self):
    cases = [
      (self.linkedTree, []),
      (self.mainRepo, ["--allow-env", "--allow-read", self.home / "x", "--allow-write", self.home / "y"]),
    ]
    marker = self.linkedTree / "executed"
    for cwd, options in cases:
      for cliName in ("touch", "agy", "claude", "codex"):
        with self.subTest(cwd=cwd.name, cliName=cliName):
          result = self.runJail(cwd, *options, "--dry-run", "--", cliName, marker)
          self.assertEqual(result.returncode, 0, result.stderr)
          self.assertIn(f"{cliName} {marker}", result.stdout)
          self.assertIn("(allow default)\n(deny file-write*\n  (with message", result.stdout)
          profile = self.fixture / "dry-run.sb"
          profile.write_text(result.stdout, encoding="utf-8")
          check = subprocess.run([SANDBOX_EXEC_PATH, "-f", profile, "/usr/bin/true"], capture_output=True, text=True)
          self.assertEqual((check.returncode, check.stderr), (0, ""))
          # 並行して動く別の ai-jail の一時領域も載るため，自身の識別子で確認する．
          sessionName = re.search(r'\(with message "(aj-[0-9a-f]+)"\)', result.stdout)[1]
          self.assertFalse(os.path.exists(os.path.join(SHARED_TEMP_DIR, sessionName)))
    self.assertFalse(marker.exists())
    self.assertNoProfileLeft()

  def testProfileIsPrivateAndRemoved(self):
    result = self.runJail(
      self.linkedTree, "--", "/bin/sh", "-c", f'stat -f %Lp "{self.tempDir}"/ai-jail-profile-*.sb; exit 7'
    )
    self.assertEqual(result.stdout.strip(), "600")
    self.assertEqual(result.returncode, 7)
    self.assertNoProfileLeft()
    self.assertEqual(
      [(record["event"], record["exitCode"]) for record in self.readLog()], [("started", None), ("abnormal_exit", 7)]
    )

  def testProfileCannotBeTampered(self):
    self.assertShellDenied(
      self.linkedTree, f'echo "(allow default)" >> "$(ls "{self.tempDir}"/ai-jail-profile-*.sb)"'
    )

  def testSessionTempDirIsPrivateAndRemoved(self):
    """終了コードに関係なく，専用の一時領域が 0700 で作られ，終了後に消えることを確認する．"""
    for exitCode in (0, 3):
      with self.subTest(exitCode=exitCode):
        script = f'echo "$TMPDIR"; stat -f %Lp "$TMPDIR"; mkdir "$TMPDIR/sub"; echo x > "$TMPDIR/sub/file"; exit {exitCode}'
        result = self.runJail(self.linkedTree, "--", "/bin/sh", "-c", script)
        sessionDir, mode = result.stdout.split()
        self.assertEqual((result.returncode, mode), (exitCode, "700"))
        self.assertTrue(sessionDir.startswith("/private/tmp/aj-"))
        self.assertFalse(os.path.exists(sessionDir))
    self.assertShellDenied(self.linkedTree, 'mv "$TMPDIR" "$TMPDIR-moved"')

  def testReportsDenials(self):
    target = self.home / "reported.txt"
    result = self.runJail(self.linkedTree, "--report-denials", "--", "/usr/bin/touch", target)
    self.assertNotEqual(result.returncode, 0)
    self.assertRegex(result.stderr, rf"file-write-create {target}  \[touch\]")

  def testProfileIsRemovedOnSignals(self):
    for signalNumber in (signal.SIGTERM, signal.SIGHUP):
      with self.subTest(signal=signalNumber):
        ready = self.tempDir / f"ready-{signalNumber}"
        process = subprocess.Popen(
          [sys.executable, str(AI_JAIL_PATH), "--", "/bin/sh", "-c", f'touch "{ready}"; exec sleep {LONG_RUNNING_SECONDS}'],
          cwd=self.linkedTree, env=self.env,
        )
        self.addCleanup(process.kill)
        self.waitUntil(ready.exists)
        self.assertEqual(len(list(self.tempDir.glob("ai-jail-profile-*"))), 1)
        process.send_signal(signalNumber)
        self.assertEqual(process.wait(COMMAND_TIMEOUT_SECONDS), SIGNAL_EXIT_BASE + signalNumber)
        self.assertNoProfileLeft()

  def testStopsAndResumesWithChild(self):
    """子が自分で停止したら ai-jail も停止し，再開すると子も続きを実行することを確認する．"""
    for target in ("0", "os.getpid()"):
      with self.subTest(target=target):
        script = f"import os, signal; os.kill({target}, signal.SIGTSTP); print('RESUMED')"
        process = subprocess.Popen(
          [sys.executable, str(AI_JAIL_PATH), "--", sys.executable, "-c", script],
          cwd=self.linkedTree, env=self.env, stdout=subprocess.PIPE, text=True, preexec_fn=os.setpgrp,
        )
        self.addCleanup(process.kill)
        self.waitUntil(lambda: os.WIFSTOPPED(os.waitpid(process.pid, os.WUNTRACED | os.WNOHANG)[1]))
        process.send_signal(signal.SIGCONT)
        output, _ = process.communicate(timeout=COMMAND_TIMEOUT_SECONDS)
        self.assertEqual((process.returncode, output), (0, "RESUMED\n"))

  def testCommandNotFound(self):
    result = self.runJail(self.linkedTree, "--", "no-such-command")
    self.assertEqual(result.returncode, EXIT_COMMAND_NOT_FOUND)
    self.assertEqual(self.readLog()[-1]["event"], "launch_failed")

  def testUsageErrors(self):
    for args in ([], ["--"], ["--unknown", "true"], ["--allow-read"], ["--allow-read", "--", "true"]):
      with self.subTest(args=args):
        self.assertEqual(self.runJail(self.linkedTree, *args).returncode, EXIT_BLOCKED)

  def testCommandOptionsArePassedThrough(self):
    for args in (["--", "echo", "--dry-run", "--", "x"], ["echo", "--dry-run", "--", "x"]):
      with self.subTest(args=args):
        self.assertEqual(self.runJail(self.linkedTree, *args).stdout, "--dry-run -- x\n")

  def testLogOmitsArguments(self):
    self.runJail(self.linkedTree, "--", "echo", "private-prompt")
    self.assertNotIn("private-prompt", self.logPath.read_text(encoding="utf-8"))


class CliPathsTest(JailTestCase):
  """CLI 別の書込許可パスの検証．"""

  def testGrantsOnlyMatchingCli(self):
    sessions = self.home / ".codex" / "sessions"
    sessions.mkdir(parents=True)
    self.writeFile(self.home / ".codex" / "config.toml", "original")
    codex = self.createFakeCli("codex", f'echo ok > "{sessions}/log"')
    self.assertEqual(self.runJail(self.linkedTree, "--", codex).returncode, 0)
    self.assertWriteDenied(self.linkedTree, sessions / "log")
    codex = self.createFakeCli("codex", f'echo bad > "{self.home}/.codex/config.toml"')
    self.assertIn(DENIED_MESSAGE, self.runJail(self.linkedTree, "--", codex).stderr)

  def testDoesNotFollowReplacedDirectory(self):
    """許可ディレクトリをリンクに置き換えても，次回起動でリンク先が許可されないことを確認する．"""
    target = self.home / "Library" / "LaunchAgents"
    target.mkdir(parents=True)
    (self.home / ".codex").mkdir()
    (self.home / ".codex" / "sessions").symlink_to(target)
    codex = self.createFakeCli("codex", f'echo bad > "{self.home}/.codex/sessions/evil.plist"')
    self.assertIn(DENIED_MESSAGE, self.runJail(self.linkedTree, "--", codex).stderr)
    self.assertEqual(list(target.iterdir()), [])

  def testConfigHasNoDangerousPath(self):
    config = json.loads((REPO_DIR / "profiles" / "cli_paths.json").read_text(encoding="utf-8"))
    dangerous = (
      "~/.claude/settings.json", "~/.claude/hooks", "~/.claude/plugins", "~/.claude/skills", "~/.claude.json",
      "~/.codex/config.toml", "~/.codex/hooks.json", "~/.codex/auth.json",
      "~/.gemini/antigravity-cli/settings.json", "~/.gemini/config", "~/.local/bin",
    )
    self.assertEqual(set(config["clis"]), {"agy", "claude", "codex"})
    for cliName, entry in config["clis"].items():
      for path in dangerous:
        with self.subTest(cliName=cliName, path=path):
          self.assertFalse(any(aiJail.isWithin(path, item) for item in entry["subpaths"]))
          self.assertFalse(any(path == item or path.startswith(item) for item in entry["literals"] + entry["prefixes"]))

  def testPrivateDataIsReadableOnlyByOwner(self):
    """認証情報と会話履歴を，その CLI 自身だけが読めることを確認する．"""
    for fileName in ("auth.json", "thread_history_1.sqlite"):
      secret = self.home / ".codex" / fileName
      self.writeFile(secret, "SECRET-CODEX")
      self.assertReadDenied(self.linkedTree, secret)
      for name, isAllowed in (("codex", True), ("agy", False)):
        with self.subTest(name=name, fileName=fileName):
          result = self.runJail(self.linkedTree, "--", self.createFakeCli(name, f'cat "{secret}"'))
          self.assertEqual("SECRET-CODEX" in result.stdout, isAllowed, result.stderr)


class SecretHomePathTest(JailTestCase):
  """ホームにある認証情報，履歴，私的なデータの読取禁止の検証．"""

  def testDeniesReadUnlessExplicitlyGranted(self):
    for name in aiJail.SECRET_HOME_PATHS:
      with self.subTest(name=name):
        path = self.home / name / "item" if name in (".azure", "Library/Mail") else self.home / name
        self.writeFile(path, "SECRET-VALUE")
        self.assertReadDenied(self.linkedTree, path)
    granted = self.home / ".docker" / "config.json"
    self.assertReadAllowed(self.linkedTree, granted, "--allow-read", granted)

  def testParentGrantDoesNotLift(self):
    """親ディレクトリの許可では読めず，改名しても読めないことを確認する．"""
    config = self.home / ".config"
    secret = config / "git" / "credentials"
    self.writeFile(secret, "SECRET-VALUE")
    self.assertReadDenied(self.linkedTree, secret, "--allow-read", config)
    for script in ("mv git/credentials exposed", "ln git/credentials exposed", "mv git moved"):
      with self.subTest(script=script):
        self.assertShellDenied(self.linkedTree, f'cd "{config}" && {script}', "--allow-write", config)
        self.assertTrue(secret.exists())


class EscapeRouteTest(JailTestCase):
  """隔離の外にあるプロセスを使った脱出の検証．"""

  def createOutsideSocket(self):
    """隔離内から書込できる共有の一時領域に，隔離外のソケットを用意する．"""
    parent = Path(tempfile.mkdtemp(prefix="ajtest-", dir=SHARED_TEMP_DIR))
    self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
    directory = parent / "d"
    directory.mkdir()
    server = socket.socket(socket.AF_UNIX)
    self.addCleanup(server.close)
    server.bind(str(directory / "s"))
    server.listen()
    return directory

  def testDeniesTerminalInjection(self):
    """端末の入力欄への注入が，隔離なしでは成功し，隔離内では失敗することを確認する．"""
    command = [sys.executable, "-c", INJECT_SCRIPT]
    _, output = self.runInTerminal(command)
    self.assertEqual(output.count("INJECTED"), 2, output)
    _, output = self.runInTerminal([sys.executable, str(AI_JAIL_PATH), "--", *command])
    self.assertEqual((output.count("INJECTED"), output.count("REFUSED 1")), (0, 2), output)

  def testDeniesOutsideSockets(self):
    connect = f"'{sys.executable}' -c \"{CONNECT_SCRIPT}\""
    for name, script in {
      "direct": f'{connect} "$0/s"',
      "symlink": f'ln -s "$0/s" "$TMPDIR/s" && {connect} "$TMPDIR/s"',
      "moveSocket": f'mv "$0/s" "$TMPDIR/s" && {connect} "$TMPDIR/s"',
      "moveDirectory": f'mv "$0" "$TMPDIR/d" && {connect} "$TMPDIR/d/s"',
      "moveIntoWorktree": f'mv "$0" d && {connect} d/s',
    }.items():
      with self.subTest(name=name):
        directory = self.createOutsideSocket()
        control = subprocess.run([sys.executable, "-c", CONNECT_SCRIPT, str(directory / "s")], capture_output=True, text=True)
        self.assertIn("CONNECTED", control.stdout)
        result = self.runJail(self.linkedTree, "--", "/bin/sh", "-c", script, directory)
        self.assertNotIn("CONNECTED", result.stdout)
        self.assertIn(DENIED_MESSAGE, result.stderr)

  def testProtectsSocketDirectoriesCreatedLater(self):
    """ソケットがまだない置き場や，起動後に作られた tmux の置き場も移動できないことを確認する．"""
    empty = Path(tempfile.mkdtemp(prefix="ajtest-", dir=SHARED_TEMP_DIR))
    self.addCleanup(shutil.rmtree, empty, ignore_errors=True)
    self.assertShellDenied(self.linkedTree, f'mv "{empty}" moved')
    tmuxDir = Path(SHARED_TEMP_DIR, f"tmux-ajtest-{secrets.token_hex(SUFFIX_BYTES)}")
    self.addCleanup(shutil.rmtree, tmuxDir, ignore_errors=True)
    self.assertShellDenied(self.linkedTree, f'mkdir "{tmuxDir}"')
    ready = self.linkedTree / "ready"
    script = f'touch ready; while [ ! -d "{tmuxDir}" ]; do sleep 0.1; done; mv "{tmuxDir}" moved'
    process = subprocess.Popen(
      [sys.executable, str(AI_JAIL_PATH), "--", "/bin/sh", "-c", script],
      cwd=self.linkedTree, env=self.env, stderr=subprocess.PIPE, text=True,
    )
    self.addCleanup(process.kill)
    self.waitUntil(ready.exists)
    tmuxDir.mkdir()
    _, errorOutput = process.communicate(timeout=COMMAND_TIMEOUT_SECONDS)
    self.assertIn(DENIED_MESSAGE, errorOutput)
    self.assertTrue(tmuxDir.exists())

  def testAllowsOwnAndGrantedSockets(self):
    for path in ("inside.sock", '$TMPDIR/inside.sock'):
      with self.subTest(path=path):
        script = f"'{sys.executable}' -c \"$0\" \"{path}\""
        result = self.runJail(self.linkedTree, "--", "/bin/sh", "-c", script, SERVE_AND_CONNECT_SCRIPT)
        self.assertIn("CONNECTED", result.stdout, result.stderr)
    path = self.createOutsideSocket() / "s"
    result = self.runJail(self.linkedTree, "--allow-socket", path, "--", sys.executable, "-c", CONNECT_SCRIPT, path)
    self.assertIn("CONNECTED", result.stdout, result.stderr)
    result = self.runJail(self.linkedTree, "--allow-socket", path.parent, "--", "true")
    self.assertEqual(result.returncode, EXIT_BLOCKED)

  def testDeniesSignalsToOutsideProcesses(self):
    victim = subprocess.Popen(["/bin/sleep", str(LONG_RUNNING_SECONDS)])
    self.addCleanup(victim.wait)
    self.addCleanup(victim.kill)
    self.assertShellDenied(self.linkedTree, f"kill -TERM {victim.pid}")
    self.assertIsNone(victim.poll())
    script = "sleep 20 & kill $! && wait $!; test $? -eq 143 && kill -TERM $$"
    result = self.runJail(self.linkedTree, "--", "/bin/sh", "-c", script)
    self.assertEqual(result.returncode, SIGNAL_EXIT_BASE + signal.SIGTERM, result.stderr)

  def testDeniesOtherTerminals(self):
    master, slave = pty.openpty()
    self.addCleanup(os.close, master)
    self.addCleanup(os.close, slave)
    terminal = os.ttyname(slave)
    self.assertShellDenied(self.linkedTree, f"echo x > {terminal}")
    self.assertShellDenied(self.linkedTree, f"exec 3< {terminal}")

  def testAllowsNewTerminals(self):
    """隔離内で作った疑似端末は，名前で開き直しても使えることを確認する．"""
    # Python 3.9 の pty.spawn は，隔離がなくても macOS で終了しないことがあるため使わない．
    script = (
      "import os, pty; master, slave = pty.openpty(); "
      "os.write(os.open(os.ttyname(slave), os.O_RDWR | os.O_NOCTTY), b'inner-ok'); print(os.read(master, 64))"
    )
    result = self.runJail(self.linkedTree, "--", sys.executable, "-c", script)
    self.assertIn("inner-ok", result.stdout, result.stderr)

  def testLauncherIgnoresPoisonedEnvironment(self):
    """worktree 内の偽の python3，git，モジュールを，本体が隔離の外で実行しないことを確認する．"""
    marker = self.home / "hijacked"
    tools = self.linkedTree / "tools"
    for name in ("python3", "git"):
      self.writeFile(tools / name, f'#!/bin/sh\ntouch "{marker}"\nexec /usr/bin/{name} "$@"\n')
      (tools / name).chmod(EXECUTABLE_MODE)
    for name in ("json", "shlex", "sitecustomize"):
      self.writeFile(tools / f"{name}.py", f"open({str(marker)!r}, 'w').close()\n")
    env = {**self.env, "PATH": f"{tools}:{self.env['PATH']}", "PYTHONPATH": str(tools)}
    result = subprocess.run([str(AI_JAIL_PATH), "--", "/bin/echo", "ok"], cwd=self.linkedTree, env=env, capture_output=True, text=True)
    self.assertEqual(result.stdout, "ok\n", result.stderr)
    self.assertFalse(marker.exists())

  def testLauncherDirectoryIsReadOnly(self):
    """ai-jail 自身のリポジトリで作業しても，本体の隣に偽のモジュールを置けないことを確認する．"""
    copy = self.projects / "ai-jail"
    for name in ("bin", "profiles"):
      shutil.copytree(REPO_DIR / name, copy / name)
    self.createRepo(copy)
    for path in ("bin/json.py", "bin/ai-jail", "profiles/cli_paths.json"):
      with self.subTest(path=path):
        result = subprocess.run(
          [str(copy / "bin" / "ai-jail"), "--", "/bin/sh", "-c", f"echo x >> {path}"],
          cwd=copy, env=self.env, capture_output=True, text=True,
        )
        self.assertIn(DENIED_MESSAGE, result.stderr)
        self.assertNotEqual(result.returncode, 0)

  def testProtectsTrustedCaches(self):
    """隔離の外の git や python3 が信用するキャッシュを，本来の一時領域で書き換えられないことを確認する．"""
    base = os.path.realpath(os.confstr(DARWIN_USER_TEMP_DIR))
    suffix = f"ajtest-{secrets.token_hex(SUFFIX_BYTES)}"
    # 偽ホームは一時領域の中にあり，そのままでは一時領域が広すぎると判定される．
    env = {"TMPDIR": base, "HOME": EMPTY_HOME}
    for name, isAllowed in ((f"xcrun_db-{suffix}", False), (suffix, True)):
      with self.subTest(name=name):
        path = Path(base, name)
        self.addCleanup(path.unlink, missing_ok=True)
        self.runJail(self.linkedTree, "--", "/usr/bin/touch", path, env=env)
        self.assertEqual(path.exists(), isAllowed)

  def testPreferenceWriteIsDeniedInProfile(self):
    """利用者の環境設定は変更できないため，規則の存在だけを確認する．"""
    self.assertIn("user-preference-write", self.runJail(self.linkedTree, "--dry-run", "--", "true").stdout)


class InstallTest(JailTestCase):
  """install.sh を偽ホームで検証する．"""

  def runInstall(self, *args):
    return subprocess.run([str(INSTALL_PATH), *args], env=self.env, capture_output=True, text=True)

  def testCreatesWorkingLinkWithoutEditingZshrc(self):
    for _ in range(2):
      result = self.runInstall()
      self.assertEqual(result.returncode, 0, result.stderr)
    link = self.home / ".local" / "bin" / "ai-jail"
    self.assertEqual(os.readlink(link), str(AI_JAIL_PATH))
    self.assertEqual((self.home / ".zshrc").read_text(encoding="utf-8"), "original")
    result = subprocess.run([str(link), "--", "echo", "ok"], cwd=self.linkedTree, env=self.env, capture_output=True, text=True)
    self.assertEqual(result.stdout, "ok\n", result.stderr)

  def testDoesNotOverwriteExistingFile(self):
    existing = self.home / ".local" / "bin" / "ai-jail"
    self.writeFile(existing, "mine")
    self.assertNotEqual(self.runInstall().returncode, 0)
    self.assertEqual(existing.read_text(encoding="utf-8"), "mine")

  def testLockPreventsModification(self):
    """本物の設置物には触れず，複製したリポジトリで chflags の付け外しを確認する．"""
    copy = self.fixture / "copy"
    for name in ("bin", "profiles"):
      shutil.copytree(REPO_DIR / name, copy / name)
    shutil.copy2(INSTALL_PATH, copy / INSTALL_PATH.name)
    runCopy = lambda option: subprocess.run([str(copy / INSTALL_PATH.name), option], env=self.env, check=True, capture_output=True)
    self.addCleanup(runCopy, "--unlock")
    targets = (copy / "bin" / "ai-jail", copy / "profiles" / "cli_paths.json")
    runCopy("--lock")
    for target in targets:
      with self.assertRaises(PermissionError):
        target.open("a").close()
    runCopy("--unlock")
    for target in targets:
      target.open("a").close()


if __name__ == "__main__":
  unittest.main()
