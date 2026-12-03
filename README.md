# Murmur

按日期补写日记并存入 [Memos](https://github.com/usememos/memos) 的极简网页入口（PWA）。

手机上打开网页即可看到当月哪几天空着、哪几天已写，点空白日期用语音输入法口述或直接打字，提交后自动加上 `#日记 YYYY-MM-DD 周X` 首行并按目标日期写进 Memos。

## 功能

- **月历缺天视图**：按周一到周日展示整月记录状态，可翻看历史月份
- **直写与补写**：点空白日期直接新建并对齐目标日期（`displayTime` / `createTime`）；写完自动跳到下一个空缺日
- **同页查看与修改**：点已写日期直接查看、补充或修改（兼容旧格式日记）
- **本地防丢草稿**：未提交内容实时暂存在浏览器 `localStorage`，切去翻手机相册也不丢字
- **PWA**：手机浏览器添加到主屏幕后可像 App 一样打开

## 部署

```bash
git clone https://github.com/VaneEcho/murmur.git
cd murmur
cp .env.example .env   # 如需密码登录，设置 MURMUR_PASSWORD
docker compose up -d --build
```

打开 `http://服务器IP:5330/settings`，填写 Memos 地址、API Token 和日记标签（默认 `日记`），点击「测试连接」验证后保存即可。

从旧版升级时，如果 `./data/murmur.db` 已存在，会自动迁移其中的 Memos 地址、Token 和日记标签到 `./data/config.json`。

本地开发：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn backend.main:app --reload --port 8080
```
