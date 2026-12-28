# ai-jail 設計書（確定版）

## 1．概要と目的

`ai-jail` は，`agyy`（`agy --dangerously-skip-permissions`）をはじめとする自動実行系 AI CLI を，macOS 標準の `sandbox-exec`（Seatbelt）を用いてファイルシステム最小権限へ隔離する軽量ラッパー CLI である．

### 解決する課題

- `--dangerously-skip-permissions` を有効にした AI CLI では，悪意あるリポジトリ内テキスト由来のプロンプトインジェクションや AI のパス誤認が1回起きるだけで，`~/.ssh`，`~/.aws`，`~/Library/Keychains`，Apple Developer 証明書（`.p8` / `.p12` / `.mobileprovision`），Obsidian 保管庫，他64個の worktree へ到達しうる．
- シェルレベルの `rm-guard` は，Python・Node・Swift からの直接 `unlink` や `/bin/rm` 絶対パス呼び出し，あるいは `~/.claude/settings.json` や `rm-guard` 自体の書き換えによって回避されうる．

### 設計原則と確定方針

- **実装言語・構成**：独立リポジトリ，**Python 3 標準ライブラリのみ（外部依存ゼロ）**．TCC / アクセシビリティ権限不要．
- **隔離スコープ（MVP）**：**ファイルシステム隔離に専念し，ネットワーク通信は許可する**（AI CLI 自身が API / GitHub 通信を必須とするため，持ち出される秘密ファイル自体の読取遮断と自己保護に集中する）．
- **worktree 内 `.env` の扱い**：対象 worktree 自身の直下にある `.env*` も**既定で読取禁止**とし，テスト実行等で必要なときだけ `--allow-env` で明示許可する．
- **`git worktree` 動作互換**：親リポジトリの `.git/worktrees/<name>` および共有 `.git/objects`・`refs` へのアクセスは自動解決して許可しつつ，`.git/hooks` と `.git/config` への書込は禁止する．
- **バックエンド抽象化**：将来 `sandbox-exec` が廃止された場合に別隔離機構へ差し替え可能な関数境界を持つ．
- **絵文字禁止・コード規約準拠**：2スペースインデント，camelCase，日本語コメント，定数化，明示的エラーハンドリング．

## 2．CLI インターフェース

```text
ai-jail [--allow-env] [--allow-read PATH]... [--allow-write PATH]... [--dry-run] [--] <cmd> [args...]
```

### 日常運用（透過エイリアス）

```zsh
alias agyy='ai-jail -- agy --dangerously-skip-permissions'
```

### 起動前ガード（ハード拒否）

- 起動時に `git rev-parse --show-toplevel`（worktree ルート），`git rev-parse --git-dir`（worktree 固有 gitdir），`git rev-parse --git-common-dir`（親リポ共有 `.git`）を解決し，`os.path.realpath` で正規化する．
- 以下のいずれかに該当する場合は，コマンドを起動せず `exit 2` で即時拒否する．
  - git リポジトリ外（worktree ルート取得失敗）
  - 解決結果が `$HOME`，`/Users/Rhara/Projects`，`/Users/Rhara/Projects/CreateApp` 直下（広すぎる親ディレクトリ）
- `--allow-read` / `--allow-write` に渡されたパスも `realpath` 正規化し，絶対禁止資格情報パス（`~/.ssh`，`~/Library/Keychains` 等）の指定は拒否する．
- `--dry-run` 指定時は生成される Seatbelt（`.sb`）プロファイル全文と起動予定コマンドを標準出力へ表示して終了する．

## 3．Seatbelt（`.sb`）最小権限ポリシー設計

一時 `.sb` ファイルは権限 `0600` で `$TMPDIR` 配下に生成し，`try ... finally` で子プロセス終了時に確実に削除する．

### 書込ポリシー（デフォルト拒否＋最小許可）

- ベース規則：`(version 1) (allow default) (deny file-write*)`
- **書込許可**：
  - 現在の対象 worktree ルート（`subpath`）
  - worktree 動作に必要な親リポの `gitDir`（`.git/worktrees/<name>`）および `gitCommonDir` 配下の `objects`・`refs`・`logs`・`packed-refs`
  - `$TMPDIR` および `/tmp` 配下の作業用一時領域
  - 対象 AI CLI 自身が動作に必須とするキャッシュ・セッション保存領域（`profiles/cli_paths.json` で最小ホワイトリスト管理）
- **書込禁止（自己保護・優先 deny）**：
  - `~/.claude/settings.json`，`~/.claude/rm-guard`，`~/.local/state/devflow/ai-jail*`
  - `~/.gitconfig`，`~/.zshrc`，`~/.zprofile`，`~/.zshenv`
  - `gitCommonDir/hooks`，`gitCommonDir/config`，対象 worktree 内 `.git/hooks`
  - 補助防御として，主要防御スクリプト本体には `chflags uchg` を併用し，Seatbelt 外からの改ざんも抑止する．

### 読取禁止ポリシー（機密漏洩遮断）

- **資格情報・署名資産**：`~/.ssh`，`~/.aws`，`~/.gnupg`，`~/Library/Keychains`，`*.p8`，`*.p12`，`*.mobileprovision`
- **`.env` ファイル**：既定ですべての `.env` / `.env.*` の読取を禁止する．`--allow-env` 指定時のみ，現在の対象 worktree 直下の `.env*` に限定して読取を許可する（他 worktree の `.env*` は常に禁止）．
- **非対象領域**：対象外の `/Users/Rhara/Projects/*`（特に他64個の `CreateApp/*` worktree 群）および `/Users/Rhara/Obsidian`．

## 4．`devflow` / `Subghost` 連携とバックエンド抽象化

- **監査ログ出力**：起動・事前拒否・異常終了イベントを `~/.local/state/devflow/ai-jail.jsonl`（権限 `0600`，`O_APPEND`）へ1行1 JSON で記録する．

```json
{"schemaVersion":1,"ts":1766850000,"event":"blocked_outside_worktree","cwd":"/Users/Rhara/Projects/CreateApp","cmd":"agy","allowEnv":false,"exitCode":2}
```

- `Subghost` は `ai-jail.jsonl` の拒否イベントを読み取り，ノッチへ静かに警告表示できる．
- **バックエンド抽象化**：`SandboxPolicy` データモデルと実行関数 `runBackend(policy, cmdArgs)` を分離し，現行の `SandboxExecBackend` を将来的に別隔離機構へ差し替え可能にする．

## 5．ファイル構成（Python 3 標準ライブラリのみ）

```text
ai-jail/
├── DESIGN.md
├── bin/
│   └── ai-jail          # Python 3 標準ライブラリ単一実行ファイル
├── profiles/
│   └── cli_paths.json   # CLI 別（agy / claude / codex 等）の最小書込許可パス定義
├── tests/
│   └── test_ai_jail.py
└── install.sh           # ~/.local/bin/ai-jail へのシンボリックリンク配置
```

## 6．段階的 MVP 実装計画

- **Step 1**：`git-dir` / `git-common-dir` 解決，親ディレクトリ拒否ガード，`--dry-run` による `.sb` プロファイル生成を実装する．
- **Step 2**：`sandbox-exec` 実行，一時 `.sb` の確実な削除，`--allow-env` 制御，`ai-jail.jsonl` への監査ログ出力を実装する．
- **Step 3**：`agy` / `claude` / `codex` 実機実行で必要な最小キャッシュパスを `cli_paths.json` へ確定し，`.zshrc` の `agyy` エイリアスへ接続する．

## 7．検証テストケース

1. **worktree 外拒否テスト**：`/Users/Rhara/Projects/CreateApp` 直下および `$HOME` で `ai-jail -- true` を実行し，`exit 2` で即時拒否され `ai-jail.jsonl` に記録されること．
2. **機密読取・`.env` 既定遮断・自己改ざん遮断テスト**：テスト用 worktree 内から `~/.ssh/config` 読取，対象 worktree 内 `.env` 読取（`--allow-env` なし），`~/.claude/rm-guard` 書込，`.git/hooks` 書込がいずれも `Operation not permitted` で失敗すること．
3. **正常動作と `--allow-env` テスト**：対象 worktree 内でのファイル書込・`git status` / `git commit` が成功し，`--allow-env` 付与時のみ対象 worktree の `.env` 読取が成功して他 worktree の `.env` は引き続き拒否されること．
