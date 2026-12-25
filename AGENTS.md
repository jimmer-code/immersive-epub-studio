# immersive-epub-studio

Clean BYOK bilingual EPUB 2/3 translator (local Web Studio + CLI) with offline-verifiable Ed25519 lifetime licenses ($19 via Creem.io).

## 运维登记

- 登记真理源：`~/ops-hub/portfolio.yaml`（项目名 `epub-store`）
- 服务器：首尔 `tencent`
- 商城与发卡入口：`https://br.acity.me/store/epub`（Caddy `/store/epub*` 反代至 `127.0.0.1:4380`）
- 运行形态：systemd `epub-store.service`（`/opt/node24/bin/node /opt/epub-store/server.ts`），数据 `/var/lib/epub-store/store.json`，密钥 `/etc/epub-store.env`（`0600`）
- GitHub：`https://github.com/jimmer-code/immersive-epub-studio`
