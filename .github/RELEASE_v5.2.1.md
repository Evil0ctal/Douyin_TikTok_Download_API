## What's new

**Merry Christmas, everyone! 🎄** And thank you for the reports and pull
requests, which is where nearly everything in this release comes from. Short
links now leave from the exits your identities already use, instead of a random
proxy (#855). A download that failed before its post was fetched can be deleted
(#854). Old TikTok short links work again (#857). The self-check no longer warns
that native TikTok signing is out of date when it is not (#852). And two errors
now say what went wrong: risk control names the rule it matched (#856), and a
TikTok post withheld from guests asks for a login (#858).

### Upgrading

Installed with the script on 5.1.6 or later, in the install directory:

```bash
./dtkctl upgrade
```

On 5.1.5 or earlier, `dtkctl` has no `upgrade` yet, so this once:

```bash
cd /opt/dtk && git pull           # or ~/dtk - wherever you installed it
bash install/install.sh --upgrade # install/install.zh.sh for the Chinese one
```

It checks out `v5.2.1`, pulls 5.2.1, backs the database up, migrates, restarts
and writes `DTK_IMAGE_TAG=5.2.1` into `.env` itself; there is nothing to edit.

**Coming from 5.1.13 or earlier, read the
[5.2.0 notes](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/releases/tag/v5.2.0)
first**: that release removes Bilibili and deletes its data.

By hand:

```bash
cd /opt/dtk && git pull
export COMPOSE_ENV_FILES=.env   # without this, `image:` ignores the root .env
# DTK_IMAGE_TAG=latest needs no edit; a pinned one becomes 5.2.1 - no `v`, see the tag table
docker compose -p dtk -f docker/compose.yml pull api worker downloader transcriber
docker compose -p dtk -f docker/compose.yml build browser-rpc   # with --profile browser
docker compose -p dtk -f docker/compose.yml run --rm migrate
docker compose -p dtk -f docker/compose.yml up -d
```

From 5.2.0 there are no new migrations and no new settings, and API keys need
nothing. Your data is untouched.

### Added

- **`UPSTREAM_RISK_CONTROL` says which rule matched** (#856), in
  `details.classification_rule`: the same name the Logs page shows, for callers
  that cannot read the log. `signature.refused` and `signature.rejected` are
  about how the request was signed, so they are no reason to flag a proxy as
  bad. The field is left out when no rule is known, and the MCP message names
  the rule too. Thanks to [@huynk-04](https://github.com/huynk-04).

### Changed

- **Short links leave from the exits the platform's identities use** (#855): the
  proxy an identity is bound to, or this host for an identity with none. They
  used to leave through any healthy proxy in the table. An exit that cannot
  connect gives way to another of the same platform's, three at most. If all of
  those identities have a proxy and none of the proxies is healthy, the link is
  refused; this host is not used instead. A platform with no identities yet, or
  only reserved ones, still gets a random healthy proxy, or this host if you have
  no proxies.
  **If you have proxies, check this**: when even one identity of a platform has
  no proxy, that platform's short links can now leave from this host, as that
  identity's requests always did. dtk mints such an identity itself once every
  proxy has one. To keep this host out, turn `pool.<platform>.direct_egress` off
  and retire the identities that have no proxy; an identity cannot be moved to
  another exit.
- **`?proxy=` and `?identity=` cover the short link as well.** The hop that
  follows it goes through your proxy, or from that identity's exit. It used to
  ignore both. It is not moved to another exit when it fails: the answer is then
  `INTERNAL` (500) with `details.reason: expand_failed`.
- **`dtk fetch` follows short links from the same exits.** It used to go out
  from this host. `--proxy` still overrides it.
- **A TikTok link that names no user is normalised to
  `https://www.tiktok.com/@/video/<id>`**, for example in the `url` of
  `GET /api/v1/tools/parse-url`. It was `/video/<id>`, which TikTok answers with
  its 404 page. If you store or compare these URLs, expect the new form. dtk now
  accepts the old one too; until now it gave it out and then refused it.
- **Two errors changed code.** When the downloader answers and refuses, deleting
  files returns `INTERNAL` (500) with `details.cause: downloader_refused` and its
  own words in `details.refusal`; `DOWNLOADER_UNAVAILABLE` now only means it did
  not answer. A TikTok post withheld as classified returns
  `IDENTITY_LOGIN_REQUIRED` (503) with `details.cause: classified_content`
  instead of `UPSTREAM_CHANGED`, or instead of `NOT_FOUND` when downloading it.
  If your client checks for the old codes, add the new ones.

### Fixed

- **A download that failed before its post was fetched could not be deleted**:
  every try answered `503 DOWNLOADER_UNAVAILABLE` (#854). It is now marked as cleaned
  up. Deleting a whole post had the same fault with a worse result: with such a
  download beside a finished one, the finished files were removed while the
  answer said nothing had been. Rows left over from earlier versions can be
  deleted from the console after the upgrade. Thanks to
  [@Tardisyuan](https://github.com/Tardisyuan).
- **Files could be left on disk that nothing could delete**, when a download was
  cancelled, its files were deleted, and its task ran after that. Such a run now
  takes the "Cleaned up" mark off the record, so the files can be deleted again.
  Files already left behind this way stay on disk: to remove them, download the
  post again and delete that download.
- **`v.douyin.com` and TikTok short links failed with `the short link could not
  be followed`** when the proxies could not reach the platform, even for
  identities that fetch directly (#855). See Changed. Thanks to
  [@Tardisyuan](https://github.com/Tardisyuan).
- **A SOCKS proxy that accepted the connection and then went silent held a
  worker slot for good** when a short link was followed through it. The hop now
  ends within 20 seconds. Nothing to do.
- **Old TikTok short links failed with `INVALID_URL`** (#857): they lead to
  `/@/video/<id>`, with no user name, which dtk did not recognise. The same goes
  for `/@/photo/<id>`. `m.tiktok.com/v/<id>.html`, `/embed/<id>` and `item_id=`
  links failed the same way in `POST /api/v1/parse`, batches and MCP, and work
  now too. Thanks to [@XP1](https://github.com/XP1) for the report
  and [@Beehtrix](https://github.com/Beehtrix) for the pull request (#859).
- **TikTok search links were recognised only when `q` came first**: a link like
  `/search?lang=en&q=cats` came back as `unknown`. Search links are still not
  something dtk can fetch, but they are now named as such. Thanks to
  [@farisbasha](https://github.com/farisbasha) (#861).
- **A TikTok post that needs a login was reported as `UPSTREAM_CHANGED`**
  (#858). TikTok sends guests an empty stub for posts it marks as classified,
  and dtk took that for a changed response. The error now asks for a signed-in
  identity, which may be given the post; the troubleshooting guide says how to
  name one in the request. In a list, such a post used to fail the whole page and
  is now left out. Thanks to [@XP1](https://github.com/XP1).
- **The self-check warned `signing_build_drift` for TikTok when nothing was
  wrong** (#852). TikTok serves several webmssdk builds at once, and the check
  compared the build number and a hash that changes even within one build. It now
  compares `sdkVersion` only. If you changed
  `signing.mode` because of that warning, you can change it back. Thanks to
  [@kedaibiao2026](https://github.com/kedaibiao2026).

### Security

- **Short links could reveal an address you meant to keep to yourself.**
  `dtk fetch` followed them from this host even when every identity was behind a
  proxy, and a request with `?proxy=` had its short link followed through the
  instance's own proxies, or from this host when there were none. `dtk fetch` now
  uses the exits the platform's identities use, and `?proxy=` covers the short
  link as well; see Changed.

---

## 本次更新

**祝大家圣诞节快乐！🎄** 也谢谢大家提的 issue 和 PR，这个版本的内容几乎都来自这些反馈。短链现在从你的身份本来就在用的出口出去，不再随机挑一个代理（#855）。在抓到作品之前就失败的下载可以删除了（#854）。TikTok 的旧短链又能用了（#857）。TikTok 原生签名没有过期时，自检不会再误报它过期（#852）。另外有两个错误现在会说清楚原因：风控错误会写明命中了哪条规则（#856），TikTok 不给游客看的作品会提示你要登录（#858）。

### 升级方式

用脚本装的 5.1.6 及以后的版本，在安装目录里：

```bash
./dtkctl upgrade
```

5.1.5 及更早的版本，`dtkctl` 里还没有 `upgrade`，这一次要这样：

```bash
cd /opt/dtk && git pull           # 或 ~/dtk，装在哪就在哪
bash install/install.zh.sh --upgrade # 英文版用 install/install.sh
```

它会 checkout `v5.2.1`、拉取 5.2.1、备份数据库、迁移、重启，并自己把 `DTK_IMAGE_TAG=5.2.1` 写进 `.env`，不需要手改任何东西。

**从 5.1.13 或更早的版本升级，请先看 [5.2.0 的发布说明](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/releases/tag/v5.2.0)**：那个版本移除了 B 站，并且会删除 B 站的数据。

手工升级：

```bash
cd /opt/dtk && git pull
export COMPOSE_ENV_FILES=.env   # 不加这句，image: 的插值读不到根目录的 .env
# DTK_IMAGE_TAG=latest 的不用改；钉了版本的改成 5.2.1 —— 不带 v，见文末标签表
docker compose -p dtk -f docker/compose.yml pull api worker downloader transcriber
docker compose -p dtk -f docker/compose.yml build browser-rpc   # 开了 --profile browser 时
docker compose -p dtk -f docker/compose.yml run --rm migrate
docker compose -p dtk -f docker/compose.yml up -d
```

从 5.2.0 升级没有新的迁移，没有新的设置，API Key 也不用动。数据不受影响。

### 新增

- **`UPSTREAM_RISK_CONTROL` 会说明命中了哪条规则**（#856），写在 `details.classification_rule` 里：和「日志」页显示的是同一个名字，给看不到日志的调用方用。`signature.refused` 和 `signature.rejected` 说的是请求的签名方式，不能当作代理有问题的依据。不知道是哪条规则时不带这个字段。MCP 的错误信息里也会写明规则名。感谢 [@huynk-04](https://github.com/huynk-04)。

### 变更

- **短链从该平台的身份在用的出口出去**（#855）：身份绑了代理就走那个代理，没绑代理就从本机出去。以前是从表里随便挑一个健康的代理。连不上的出口会换成同平台的另一个，最多试三个。如果这些身份都绑了代理、而代理全都不健康，这条短链会被拒绝，不会改从本机出去。还没有身份、或者只有保留身份的平台，仍然随机用一个健康的代理；没配代理时从本机出去。
  **配了代理的请留意**：某个平台哪怕只有一个身份没绑代理，这个平台的短链现在就可能从本机出去，和那个身份的请求一直以来的走法一样。每个代理都有了身份之后，dtk 会自己再铸造一个这样的身份。不想用本机出口的话，关掉 `pool.<平台>.direct_egress`，并退休没绑代理的身份；身份的出口不能更换。
- **`?proxy=` 和 `?identity=` 对短链也生效了。** 展开短链的那一跳会走你给的代理，或者走那个身份的出口。以前这一跳会忽略这两个参数。失败时不会换到别的出口，而是返回 `INTERNAL`（500），带 `details.reason: expand_failed`。
- **`dtk fetch` 展开短链也走同样的出口。** 以前是从本机出去。`--proxy` 仍然优先。
- **不带用户名的 TikTok 链接会规范成 `https://www.tiktok.com/@/video/<id>`**，比如 `GET /api/v1/tools/parse-url` 返回的 `url`。以前是 `/video/<id>`，而这个地址在 TikTok 上是 404 页面。如果你会保存或比较这些链接，请留意新的写法。旧写法 dtk 现在也接受了；以前是自己给出这个地址，再传回来却不认。
- **两种错误换了错误码。** 下载器有响应、但拒绝了请求时，删除文件会返回 `INTERNAL`（500），带 `details.cause: downloader_refused`，原话在 `details.refusal` 里；`DOWNLOADER_UNAVAILABLE` 现在只表示它没有响应。被 TikTok 标记为 classified 而不给看的作品，返回 `IDENTITY_LOGIN_REQUIRED`（503），带 `details.cause: classified_content`，不再是 `UPSTREAM_CHANGED`；下载这类作品时，则不再是 `NOT_FOUND`。如果你的客户端判断了旧的错误码，请把新的也加上。

### 修复

- **在抓到作品之前就失败的下载删不掉**：每次删除都返回 `503 DOWNLOADER_UNAVAILABLE`（#854）。现在会直接标记为已清理。删除整个作品也有同样的问题，后果更严重：同一个作品既有这样的下载、又有已完成的下载时，已完成的文件被删掉了，返回的却是什么都没删。以前版本留下的这类记录，升级后可以在控制台里删除。感谢 [@Tardisyuan](https://github.com/Tardisyuan)。
- **磁盘上可能留下怎么都删不掉的文件**：取消一个下载、删除了它的文件，之后它的任务才运行，就会这样。现在这样的任务会去掉记录上的「已清理」标记，文件可以再次删除。以前已经这样留下的文件仍在磁盘上：要清掉它们，重新下载那个作品，再删除这次下载。
- **`v.douyin.com` 和 TikTok 短链报 `the short link could not be followed`**：代理连不上平台时就会这样，哪怕身份本身是直连的（#855）。见「变更」。感谢 [@Tardisyuan](https://github.com/Tardisyuan)。
- **接受连接之后就不再响应的 SOCKS 代理会一直占着一个 worker 槽位**：经由它展开短链时就会这样。现在这一跳最多 20 秒就结束。不需要做任何事。
- **TikTok 的旧短链报 `INVALID_URL`**（#857）：它们跳转到 `/@/video/<id>`，里面没有用户名，dtk 认不出来。`/@/photo/<id>` 也一样。`m.tiktok.com/v/<id>.html`、`/embed/<id>` 和带 `item_id=` 的链接，在 `POST /api/v1/parse`、批量任务和 MCP 里也会这样失败，现在也能用了。感谢 [@XP1](https://github.com/XP1) 的反馈和 [@Beehtrix](https://github.com/Beehtrix) 的 PR（#859）。
- **TikTok 搜索链接只有 `q` 排在第一个时才认得出来**：`/search?lang=en&q=cats` 这样的链接会返回 `unknown`。搜索链接仍然不能抓取，但现在会如实标明它是搜索。感谢 [@farisbasha](https://github.com/farisbasha)（#861）。
- **需要登录才能看的 TikTok 作品被报成 `UPSTREAM_CHANGED`**（#858）。对标记为 classified 的作品，TikTok 只给游客一个空壳，dtk 误以为是响应结构变了。现在的错误会提示改用已登录的身份，它也许能拿到这个作品；怎么在请求里指定身份，见故障排查文档。以前列表里只要有一个这样的作品，整页都会失败，现在会略过它。感谢 [@XP1](https://github.com/XP1)。
- **自检在一切正常时对 TikTok 报 `signing_build_drift`**（#852）。TikTok 同时在下发好几个 webmssdk 构建，而自检比较的是构建号，以及一个同一构建里也会变的哈希。现在只比较 `sdkVersion`。如果你因为这条警告改过 `signing.mode`，可以改回去了。感谢 [@kedaibiao2026](https://github.com/kedaibiao2026)。

### 安全

- **短链可能会暴露你不想暴露的地址。** `dtk fetch` 以前从本机展开短链，哪怕所有身份都在代理后面；带 `?proxy=` 的请求，它的短链以前走的是实例自己的代理，没有代理时就从本机出去。现在 `dtk fetch` 走该平台的身份在用的出口，`?proxy=` 对短链也生效，见「变更」。

---

### Tags / 标签

|  |  |
|---|---|
| Git tag / Git 标签 | `v5.2.1` |
| `DTK_IMAGE_TAG` — this release / 这个版本 | `5.2.1` |
| `DTK_IMAGE_TAG` — this exact build / 钉死这次构建 | `sha-f09661814abc523917260dd0f1cfe8e0d8735f27` |

The Docker tag drops the `v`: `docker/metadata-action` strips it when publishing,
so `:v5.2.1` was never pushed. One value names all three published images.
`latest` and `5.2` move; pin `sha-` in production.

Docker 标签不带 `v`：`docker/metadata-action` 在发布时会把它剥掉，所以 `:v5.2.1`
这个标签从来没有被推送过。同一个值同时对应三个已发布镜像。`latest` 和 `5.2` 会移动，
生产环境请钉 `sha-`。

**Images / 镜像**: `evil0ctal/douyin_tiktok_download_api` · `evil0ctal/douyin_tiktok_download_api-downloader` · `evil0ctal/douyin_tiktok_download_api-transcriber`

**Full changelog / 完整提交记录**: https://github.com/Evil0ctal/Douyin_TikTok_Download_API/compare/v5.2.0...v5.2.1
