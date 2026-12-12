# 江岸发射台（RibWave）

**所属领域**：系统与存储  
**子方向**：畸形字节流 · RDS/UECP 广播分组块

值机登录后，在 RDS 组投喂里推进四块分组，到分组预览核对校验，再看正式播出册、废组匣和发射功率板。

## 一键起

```bash
docker compose up -d --build
```

浏览器打开 http://127.0.0.1:15217  
工号 `rib01`，口令 `rib01`

台面六页：登录、RDS组投喂、分组预览、正式播出册、废组匣、发射功率板。

本机不打包镜像时：

```bash
pip install -r requirements.txt
set PYTHONPATH=backend
uvicorn ribwave.app:app --host 127.0.0.1 --port 15211
```

库文件默认在 `data/ribwave.sqlite`。容器里用 `RIBWAVE_DB=/data/ribwave.sqlite`。

## 接口

- `POST /api/studio/login` 工号和口令
- `GET /api/studio/me`
- `GET /api/studio/reels`
- `POST /api/studio/push` 带号、十六进制、备注
- `POST /api/studio/decode`
- `GET /api/studio/on-air`
- `GET /api/studio/scrap`
- `GET /api/studio/power`
- `GET /api/studio/lanes` 带号独占裁定（切口 7，每带号唯一编码轨）

## 双编码器争用（切口 7，甲路径：首达先占）

同一带号只许一台编码器入轨。首达合规组直接入正式播出册；晚到的冲突流
（哪怕字节完全相同）当场返回 `409` 硬拒，正式播出册、废组匣、带轴时间线
全部零增，不留废组草稿。裁定的唯一事实源是 `lane_claims.reel_no` 的唯一
约束，进程内分带号锁只负责串行化压尾延迟，跨进程正确性只认数据库。
方案一经选定不调头，无乙路径开关，论证见 `docs/adr-07-encoder-lane.md`。

并发验收（对运行中的服务打真并发，核零双影落账与 p99 尾延迟预算）：

```bash
python scripts/stress_encoder_lane.py --base-url http://127.0.0.1:15217
```

