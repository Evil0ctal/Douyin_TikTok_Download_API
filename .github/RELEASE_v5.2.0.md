## What's new

**Bilibili is gone.** For copyright reasons the project no longer ships a
Bilibili crawler: the platform that came back in 5.1.6 is removed, along with
everything that existed only for it. Upgrading deletes what your instance
collected from Bilibili, so read Breaking changes first. Also in this release:
Douyin albums that mix video clips in with their pictures parse again (#847),
TikTok mints no longer fail on a usable 128-character `msToken` (#845), and the
disk guard measures the volumes dtk writes to instead of Docker's own storage
(#834).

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

It checks out `v5.2.0`, pulls 5.2.0, rebuilds browser-rpc, backs the
database up, migrates, restarts and writes `DTK_IMAGE_TAG=5.2.0` into `.env`
itself; there is nothing to edit. **Keep that backup if you might want your
Bilibili history back.** A backup carries the content snapshots - the
collected data itself - with your settings and API keys, and migration 0017
deletes the Bilibili ones from the database, so that backup is the only copy
left. Do not pass `--no-backup` this time. What no backup carries -
identities, unless asked for, and the archived posts and authors, downloads,
transcriptions, collection items and watchlist - is gone for good; see "What is in
a backup, and what is not" in the
[operations guide](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/main/documents/en/10-operations.md).

**If you edited the compose file** - bind mounts instead of the named volumes,
on Unraid for example - add these read-only mounts next to the ones you have,
or the disk guard cannot see your database disk:

```yaml
  api:
    volumes:
      - <your Postgres data>:/var/lib/dtk/postgres:ro
  worker:
    volumes:
      - <your Postgres data>:/var/lib/dtk/postgres:ro
      - <your media>:/var/lib/dtk/media:ro
```

By hand:

```bash
cd /opt/dtk
# migration 0017 deletes the Bilibili data: back up first
docker compose -p dtk -f docker/compose.yml exec api dtk backup create -o /var/lib/dtk/backups
git pull
export COMPOSE_ENV_FILES=.env   # without this, `image:` ignores the root .env
# DTK_IMAGE_TAG=latest needs no edit; a pinned one becomes 5.2.0 - no `v`, see the tag table
docker compose -p dtk -f docker/compose.yml pull api worker downloader transcriber
docker compose -p dtk -f docker/compose.yml build browser-rpc   # with --profile browser
docker compose -p dtk -f docker/compose.yml run --rm migrate
docker compose -p dtk -f docker/compose.yml up -d
```

One new migration (0017), no new settings. API keys lose `bilibili:read` and
nothing else. Your Douyin and TikTok data is untouched.

### Breaking changes

- **Bilibili is removed.** `/api/v1/bilibili/...` answers `400 INVALID_PARAM`,
  because `bilibili` is no longer a platform; its MCP tools and console pages
  are gone, Bilibili links are no longer recognised, and
  `dtk identity mint --platform bilibili` is refused. There is no replacement in
  this project; remove Bilibili calls from your clients.
- **Migration 0017 deletes your Bilibili data**: identities and their history,
  archived posts and authors, snapshots, downloads, transcriptions, collection
  items, watchlist entries, request log rows, tasks and the `pool.bilibili.*`
  settings. The downgrade restores the schema, not the data. A backup from
  before the upgrade keeps the Bilibili content snapshots and `pool.bilibili.*`
  settings; nothing keeps the rest. Media files already downloaded stay on disk under `bilibili/` in the
  media volume. To delete them, with the default named volume:
  `docker run --rm -v dtk_media-data:/media alpine rm -rf /media/bilibili`.
- **Multi-part downloads are gone.** Only Bilibili uploads a video in parts, so
  `part` is removed from `POST /api/v1/downloads`, and
  `/{platform}/video/parts` answers `404`. Request bodies refuse unknown fields: a client that
  still sends `part` gets `422`, so drop the field.
- **`/{platform}/popular` and the comments `sort` parameter are gone.** Both
  were Bilibili-only. `/popular` answers `404`; a `sort` sent with a comments
  request is ignored, and Douyin and TikTok comments come in the order they
  always did.

### Changed

- **The disk guard measures the volumes dtk writes to** - the database volume,
  the media volume and `DTK_BACKUP_DIR` - and the fullest decides. Compose now
  mounts `postgres-data` read-only into api and worker, and the media volume
  read-only into the worker. The app can measure the database volume and cannot
  list it: Postgres keeps its data directory at `0700` under its own user. A
  path that is not mounted is skipped. With the shipped compose, nothing to do;
  with your own, see Upgrading.
- **A TikTok `msToken` of 120 characters or more counts as usable** - for
  minting, for the signing page, for adopting the cookies a response sets, and
  in the console's Credentials column. The label for a shorter one now reads
  **Too short** instead of **Bootstrap only**. Nothing to do.
- **Dependencies updated**: FastAPI 0.165, SQLAlchemy 2.1.10, Pydantic 2.14.4,
  redis-py 8.2, httpx 0.29, Typer 0.29; i18next 27 and react-i18next 18 in the
  console. Nothing to do.

### Fixed

- **An author's Douyin post list failed with `UPSTREAM_CHANGED`**, naming
  `aweme_list[N].images[0].url_list`, when one of the posts was an album with a
  video clip among its pictures (#847). Most clip slides carry a picture of
  their own, but some send none, and that one slide failed the whole page. Such
  a slide now shows its clip's cover as its picture, and the clip is attached
  the way a live photo's is. Nothing to do. Thanks to
  [@duiaic](https://github.com/duiaic).
- **TikTok mints failed with `502` on a token that works** (#845). For its first
  ten seconds or so a TikTok session rotates its `msToken` about every second,
  between 128 and 152 characters, and can settle on either. browser-rpc wanted
  at least 144, so a session that settled on 128 waited the full 15 seconds and
  failed. Measured on 2026-12-05 with one session's own tokens swapped into an
  otherwise unchanged jar: 128-character tokens returned data 21 times out of
  21, 152-character ones 14 out of 16. The 2026-09-08 finding that a
  128-character token is always refused no longer holds. Rebuild browser-rpc to
  get this fix; `./dtkctl upgrade` does. Identities the console labelled
  **Bootstrap only** need nothing. Thanks to
  [@huynk-04](https://github.com/huynk-04).
- **The disk guard warned about a disk holding none of dtk's data** (#834). It
  measured `/var/lib/dtk`, where nothing is mounted, so inside the container it
  read the image's own layer: Docker's storage, shared with every other image
  on the host. It raised `capacity_warning` over that disk, could have paused
  downloads and scheduled collection over it, and never saw the media volume
  from the worker. See Changed. Thanks to
  [@Tardisyuan](https://github.com/Tardisyuan).

---

## 本次更新

**B 站支持已移除。** 出于版权原因，本项目不再提供 B 站爬虫：5.1.6 加回来的这个平台被移除，只为它存在的功能也一并移除。升级会删除你的实例从 B 站采集的数据，请先读「不兼容变更」。这个版本还有：视频片段和图片混排的抖音图集可以正常解析了（#847）；TikTok 铸造不会再因为一个可用的 128 位 `msToken` 失败（#845）；磁盘容量检查测的是 dtk 实际写入的卷，而不是 Docker 自己的存储（#834）。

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

它会 checkout `v5.2.0`、拉取 5.2.0、重新构建 browser-rpc、备份数据库、迁移、重启，并自己把 `DTK_IMAGE_TAG=5.2.0` 写进 `.env`，不需要手改任何东西。**如果你以后可能还要 B 站的历史数据，请留好这份备份。** 备份里有内容快照（也就是采集到的数据本身）以及设置和 API Key，迁移 0017 会把其中 B 站的部分从数据库里删掉，所以这份备份就是唯一的副本。这次不要加 `--no-backup`。备份从来不包含的东西——身份（除非特意勾选），以及归档的作品和作者、下载记录、转写、合集条目和关注列表——删了就找不回来，见[运维文档](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/main/documents/zh/10-operations.md)的「一个备份里有什么，没有什么」。

**如果你改过 compose 文件**——比如在 Unraid 上把命名卷换成了 bind mount——请在原有挂载旁边加上下面这几个只读挂载，否则容量检查看不到你的数据库盘：

```yaml
  api:
    volumes:
      - <你的 Postgres 数据目录>:/var/lib/dtk/postgres:ro
  worker:
    volumes:
      - <你的 Postgres 数据目录>:/var/lib/dtk/postgres:ro
      - <你的媒体目录>:/var/lib/dtk/media:ro
```

手工升级：

```bash
cd /opt/dtk
# 迁移 0017 会删除 B 站数据：先备份
docker compose -p dtk -f docker/compose.yml exec api dtk backup create -o /var/lib/dtk/backups
git pull
export COMPOSE_ENV_FILES=.env   # 不加这句，image: 的插值读不到根目录的 .env
# DTK_IMAGE_TAG=latest 的不用改；钉了版本的改成 5.2.0 —— 不带 v，见文末标签表
docker compose -p dtk -f docker/compose.yml pull api worker downloader transcriber
docker compose -p dtk -f docker/compose.yml build browser-rpc   # 开了 --profile browser 时
docker compose -p dtk -f docker/compose.yml run --rm migrate
docker compose -p dtk -f docker/compose.yml up -d
```

一个新迁移（0017），没有新设置。API Key 只会去掉 `bilibili:read`，别的不变。抖音和 TikTok 的数据不受影响。

### 不兼容变更

- **B 站已移除。** `/api/v1/bilibili/...` 返回 `400 INVALID_PARAM`，因为 `bilibili` 已经不是一个平台；相关的 MCP 工具和控制台页面都没有了，B 站链接不再被识别，`dtk identity mint --platform bilibili` 会被拒绝。本项目里没有替代方案，请从你的客户端里去掉对 B 站的调用。
- **迁移 0017 会删除你的 B 站数据**：身份及其历史、归档的作品和作者、快照、下载记录、转写、合集条目、关注列表、请求日志、任务，以及 `pool.bilibili.*` 设置。降级只恢复表结构，不恢复数据。升级前的备份保留了 B 站的内容快照和 `pool.bilibili.*` 设置，其余的都找不回来。已经下载的媒体文件留在磁盘上，在媒体卷的 `bilibili/` 目录下。要删掉它们（默认命名卷）：`docker run --rm -v dtk_media-data:/media alpine rm -rf /media/bilibili`。
- **分 P 下载已移除。** 只有 B 站会把一个视频分成多 P 上传，所以 `POST /api/v1/downloads` 去掉了 `part` 字段，`/{platform}/video/parts` 返回 `404`。请求体不接受未知字段：还在发 `part` 的客户端会收到 `422`，请去掉这个字段。
- **`/{platform}/popular` 和评论的 `sort` 参数已移除。** 两者都只有 B 站在用。`/popular` 返回 `404`；评论请求里带的 `sort` 会被忽略，抖音和 TikTok 的评论顺序和以前一样。

### 变更

- **磁盘容量检查测的是 dtk 实际写入的卷**——数据库卷、媒体卷和 `DTK_BACKUP_DIR`——以最满的那个为准。compose 现在把 `postgres-data` 只读挂进 api 和 worker，把媒体卷只读挂进 worker。应用能测量数据库卷的空间，但列不出里面的文件：Postgres 的数据目录是 `0700`，属于它自己的用户。没有挂载的路径会被跳过。用自带 compose 的不需要做任何事；用自己 compose 的见「升级方式」。
- **TikTok `msToken` 只要不短于 120 位就算可用**——铸造、签名页、采纳响应种下的 Cookie、控制台的「凭据」列都按这个标准。更短的 token 的标签从 **仅引导值** 改为 **长度不足**。不需要做任何事。
- **依赖更新**：FastAPI 0.165、SQLAlchemy 2.1.10、Pydantic 2.14.4、redis-py 8.2、httpx 0.29、Typer 0.29；控制台的 i18next 27 和 react-i18next 18。不需要做任何事。

### 修复

- **抖音作者作品列表报 `UPSTREAM_CHANGED`**，提示缺少 `aweme_list[N].images[0].url_list`：其中某个作品是图集，图片里夹着视频片段时就会这样（#847）。多数视频片段自带一张图，但有的没有，这一条就让整页作品失败。现在这样的片段用视频封面当图，视频片段的挂法和实况照片一样。不需要做任何事。感谢 [@duiaic](https://github.com/duiaic)。
- **TikTok 铸造拿到可用的 token 却以 `502` 失败**（#845）。TikTok 会话的前 10 秒左右大约每秒轮换一次 `msToken`，长度在 128 和 152 之间来回切，最后可能停在任何一种。browser-rpc 要求至少 144 位，所以停在 128 位的会话会等满 15 秒然后失败。2026-12-05 实测：把同一个会话自己的 token 换进其他 Cookie 都不变的 jar 里，128 位 token 21 次全部拿到数据，152 位 16 次里 14 次。2026-09-08 得出的「128 位 token 必被拒」已经不成立。重新构建 browser-rpc 才能拿到这个修复，`./dtkctl upgrade` 会做。控制台里标着 **仅引导值** 的身份不需要处理。感谢 [@huynk-04](https://github.com/huynk-04)。
- **磁盘容量检查为一块根本不存 dtk 数据的盘报警**（#834）。它测的是 `/var/lib/dtk`，而那里什么都没挂，所以在容器里读到的是镜像自己那一层：Docker 的存储，和宿主机上其他所有镜像共用。它会为这块盘报 `capacity_warning`，可能因此暂停下载和定时采集，而 worker 也从来看不到媒体卷。见「变更」。感谢 [@Tardisyuan](https://github.com/Tardisyuan)。

---

### Tags / 标签

|  |  |
|---|---|
| Git tag / Git 标签 | `v5.2.0` |
| `DTK_IMAGE_TAG` — this release / 这个版本 | `5.2.0` |
| `DTK_IMAGE_TAG` — this exact build / 钉死这次构建 | `sha-553cc2a9bd435c46670f0c1e292edd4741988ea1` |

The Docker tag drops the `v`: `docker/metadata-action` strips it when publishing,
so `:v5.2.0` was never pushed. One value names all three published images.
`latest` and `5.2` move; pin `sha-` in production.

Docker 标签不带 `v`：`docker/metadata-action` 在发布时会把它剥掉，所以 `:v5.2.0`
这个标签从来没有被推送过。同一个值同时对应三个已发布镜像。`latest` 和 `5.2` 会移动，
生产环境请钉 `sha-`。

**Images / 镜像**: `evil0ctal/douyin_tiktok_download_api` · `evil0ctal/douyin_tiktok_download_api-downloader` · `evil0ctal/douyin_tiktok_download_api-transcriber`

**Full changelog / 完整提交记录**: https://github.com/Evil0ctal/Douyin_TikTok_Download_API/compare/v5.1.13...v5.2.0
