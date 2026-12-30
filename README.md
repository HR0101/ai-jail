# ai-jail

自動実行系 AI CLI（`agy`，`claude`，`codex` など）を，macOS 標準の `sandbox-exec` でファイルシステム最小権限へ隔離するラッパーです．Python 3 標準ライブラリだけで動きます．設計の詳細は [DESIGN.md](DESIGN.md) を参照してください．

## 導入

```zsh
./install.sh          # ~/.local/bin/ai-jail にリンクを作成（~/.zshrc は変更しない）
./install.sh --lock   # 任意：本体と設定に chflags uchg を付ける（更新前に --unlock）
```

隔離内で `agy` にログインできることを確認してから，`~/.zshrc` の既存の `agyy` を次の行に置き換えます．

```zsh
alias agyy='ai-jail --allow-read ~/Projects/gh-ci-bootstrap -- agy --dangerously-skip-permissions'
```

`--allow-read` は，この環境の git フックと `gh` の実体が `~/Projects/gh-ci-bootstrap` にあるために必要です．付けないと `git commit` がフックの読取拒否で失敗します．

## 使い方

```text
ai-jail [--allow-env] [--allow-read PATH]... [--allow-write PATH]... [--allow-socket PATH]...
        [--report-denials] [--dry-run] [--] <cmd> [args...]
```

| オプション | 動作 |
|---|---|
| `--allow-env` | 対象 worktree 直下の `.env*` だけ読取を許可します |
| `--allow-read PATH` | 読取を追加で許可します |
| `--allow-write PATH` | 読取と書込を追加で許可します |
| `--allow-socket PATH` | 隔離の外にある UNIX ソケットへの接続を許可します |
| `--report-denials` | 終了後に，拒否された操作の一覧を表示します |
| `--dry-run` | プロファイル全文と起動予定コマンドを表示します |

終了コードは子プロセスの値をそのまま返します．起動拒否と引数の誤りは 2，設定の不備は 1，コマンドがない場合は 127 です．

CLI がうまく動かないときは，`--report-denials` を付けて起動すると，どのパスの許可が足りないかを調べられます．

## 隔離の内容

- **書込**：対象 worktree，git の動作に必要な領域，一時領域，`profiles/cli_paths.json` のパスだけを許可します．
- **読取禁止**：資格情報，署名資産，`.env*`，`~/Obsidian`，対象外の `~/Projects/*` を禁止します．
- **自己保護**：シェル設定，`rm-guard`，git の `hooks` と `config`，監査ログ，ai-jail 自身への書込を禁止します．
- **専用の一時領域**：起動ごとに `/private/tmp/aj-*` を作って `TMPDIR` に設定し，終了時に削除します．
- **監査ログ**：`~/.local/state/devflow/ai-jail.jsonl` に記録します．出力先は `AI_JAIL_AUDIT_LOG` で変更できます．コマンドの引数は記録しません．

### DESIGN.md にない追加の保護

| 対象 | 防ぐ内容 |
|---|---|
| 端末 | 入力欄への文字の注入（`TIOCSTI`）と，他の端末の読み書き |
| UNIX ソケット | tmux，Docker，ssh-agent，他の AI CLI などの常駐プロセスへの接続 |
| シグナル | 隔離の外のプロセスの停止 |
| 起動経路 | worktree 内の偽の `python3`，`git`，モジュールを，本体が隔離の外で実行すること |
| 共有キャッシュ | 隔離の外のコマンドが信用するキャッシュ（`xcrun_db` など）の改ざん |
| 認証情報と履歴 | `~/.azure`，`~/.docker/config.json`，シェル履歴，ブラウザ，メール，メッセージなどの読取 |
| 他の CLI | 起動した CLI 以外の認証情報と会話履歴の読取 |

認証情報と履歴は，そのパス自体を `--allow-read` で指定した場合だけ読めます．親ディレクトリの指定では読めません．

## CLI 別の注意

| CLI | 確認できた範囲 | 注意 |
|---|---|---|
| `codex` | 実際の応答，ファイル作成，`git commit` | 隔離は入れ子にできないため，`--dangerously-bypass-approvals-and-sandbox` を付けて起動します |
| `claude` | 模擬 API でのツール実行，`git commit` | キーチェーンを読めず未ログインになります．`claude setup-token` で発行した値を `CLAUDE_CODE_OAUTH_TOKEN` に設定する方法があります（未検証） |
| `agy` | 起動から認証要求まで | キーチェーンを読めず未ログインになります．隔離内でのログインが必要です．ログインが次回以降も保持されるか，ログイン後の動作と許可パスが十分かは未検証です |

`agy` の `Shared Server` は既定の `off` のままにしてください．`attach` や `--server` を使うと，ツールが隔離の外にあるサーバー側で動くおそれがあります．

## 制限

- ネットワーク通信は許可しています．読取を禁止していないファイルは，外部へ送信されえます．
- `localhost` の TCP ポートで待ち受けるサーバーへの接続は防ぎません．コードを実行できるサーバー（Jupyter など）を同時に動かさないでください．
- 同じ利用者のほかのプロセスの環境変数は読めます．Seatbelt では禁止できませんでした．クリップボードも読み書きできます．
- 次のソケットは，親ディレクトリごと移動されると接続を防げません．tmux の置き場（`tmux-*`）は常に保護します．
  - 起動後に，隔離の外のアプリが共有の一時領域へ新しく作ったディレクトリの中にあるもの
  - 共有の一時領域から5階層以上深い場所にあるもの
- tmux，Docker，ssh-agent は使えません．必要なソケットだけを `--allow-socket` で許可してください．Docker のソケットを許可すると，隔離は実質的に無効になります．
- Subghost へのフック通知も届きません．必要なら `--allow-socket ~/.subghost/run/subghost.sock` を付けてください．
- 共有の一時領域に作ったソケットは，隔離内から削除できず残ることがあります．
- 初めて使う Xcode のツールでは，`xcrun` が `couldn't create cache file` と表示することがあります．動作に影響はありません．
- 会話履歴など，CLI 自身の書込許可領域は変更できます．隔離の外でその CLI を使うと，書き換えられた内容を読み込む可能性があります．
- `open` と AppleEvent は禁止しています．ブラウザは自動で開かないため，ログイン URL は手動で開いてください．
- `.env.example` も `.env*` として扱うため，読取，改名，削除ができません．このファイルの変更を伴う `git checkout` は失敗することがあります．
- `.git/config` に書けないため，`git push -u` の追跡設定や `git config` は失敗します．
- 他の worktree の git 設定も保護するため，隔離内での `git worktree add` と `remove`，サブモジュールの追加は失敗します．
- `sandbox-exec` は Apple が非推奨としています．廃止時は `runBackend` の差し替えで対応します．

## テスト

```zsh
python3 -m unittest discover -s tests -v
```

偽のホームを一時ディレクトリに作り，実機の `sandbox-exec` で検証します．隔離は入れ子にできないため，ai-jail の中では実行できません．

## ライセンス

[MIT License](LICENSE)
