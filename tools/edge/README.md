# HiEQ 边缘流量/风险异常监测（Legacy V4.3：NPU 阵列 + MicroBlaze）

> 当前 P2 硬件为 NPU2（32×64）+ VPU1 + HDMA，已无 MicroBlaze；此目录为旧版 V4.3
> 实验资产，服务保持 disabled，不参与当前遥测/PerfMon。

板端把这块 XC7Z100 当作轻量边缘推理节点：主动出站拉取网站每分钟流量摘要，
在旧版 PL 的 64×48 INT8 GEMM 阵列上运行一个小 MLP，由 MicroBlaze v4 固件通过
mailbox 调度，结果只在 TF 卡上低频落盘。**不发告警、不改网站/防火墙行为、不保存原始 IP/UA/路径。**

## 数据流

1. 网站侧 Cloudflare Pages Functions + D1：
   - `/api/stats` 在原有访问计数之外，按分钟累计 `edge_traffic_minute`
     `(bucket, hits, views, presence, bots, telemetry)`，只存计数。
   - `/api/telemetry` 同时给当前分钟的 `telemetry` 计数 +1。
   - `/api/edge/summary?since=<bucket>`（Bearer `TELEMETRY_TOKEN`）返回
     `bucket > since` 的完整分钟行（最多 500 行），不带 `since` 返回最近 180 分钟。
2. 板端 `hieq-edge-watch` 每 60 秒：
   - 拉取 `/api/edge/summary`，在内存里维护最近 60 分钟窗口；
   - 统计本机 sshd 认证失败次数（journald，只计数）和 ESTABLISHED TCP 连接数；
   - 组成固定 48 维特征（`risk_features.py`）：12×5 分钟 bins 的 views/bots/presence
     + 12 个窗口汇总特征；
   - 调用 `hieq_edge_infer`（root，读写 `/dev/mem`）做一次 INT8 推理；
   - 结果先放内存，每 20 分钟（`EDGE_FLUSH_SECONDS=1200`）才批量追加并 `fsync`
     到 `/mnt/tf/hieq-edge/traffic-YYYYMMDD.jsonl`。30 天 / 32MB 自动清理。

## INT8 模型

- 结构：`48 -> 48 (ReLU + 硬件 requant) -> 4`，类别：
  `normal` / `traffic_spike` / `bot_scan` / `telemetry_ssh_abuse`。
- 权重：per-tensor int8；第一层 48 通道 per-channel requant 表
  （`mul/add` 走 mailbox 928..1023 staging），第二层 `QCTRL=0` 输出原始 int32 logits。
- 硬件路径（`hieq_edge_infer.c`）：
  - PS 把 W1 写 W cache step 0..47、W2 写 step 48..95，输入写 A page 0；
  - MicroBlaze 门铃 1：`type3 SET_QTBL` + `type4 HOST_GEMM(K=48, page0, wbase0)`；
  - PS 从 C 读 48 个 int8 hidden，写入 A page 1；
  - MicroBlaze 门铃 2：`QCTRL=0` + `HOST_GEMM(K=48, page1, wbase48)`；
  - PS 读 4 个 int32 logits，argmax 为分类结果。
- 单次推理约 0.7 ms，MB jobs +2；实测与 numpy 参考逐位一致（`risk_selftest.json` 12/12）。
- 模型是合成数据训练的 MVP（固定种子），以后有真实流量历史后可用
  `python tools/edge/train_risk_model.py` 重新生成 `risk_model.bin` / `risk_model_meta.json`。

## 文件

- `risk_features.py`：训练/板端共用的 48 维特征提取（纯 Python stdlib）。
- `train_risk_model.py`：PyTorch 合成数据训练 + INT8 量化 + 导出模型/自测向量。
- `risk_model.bin` / `risk_model_meta.json`：部署模型与量化/类别元数据。
- `risk_selftest.json`：PC 与板端硬件逐位比对用测试向量。
- `hieq_edge_infer.c`：板端 NPU+MB 推理/状态助手（setuid root；`--status` 供遥测读取 NPU/MB/SLCR）。
- `hieq-edge-watch.py`：板端常驻监测服务（systemd `hieq-edge-watch.service`）。
- `hieq-edge.env.example`：板端 `/etc/hieq-edge.env` 示例（token 复用 `/etc/hieq-telemetry.env`）。

## 板端部署（默认 hieq 账户）

软件、模型、配置和运行服务都在 `hieq` 下；只有读 `/dev/mem` 的硬件助手
`/usr/local/bin/hieq_edge_infer` 是 root 所有并带 setuid 位（仅映射 NPU/MBX/SLCR
固定页，支持 `--status` 读取硬件状态和默认 INT8 推理）。

```sh
# 由 root 执行的一次性安装
install -d -o hieq -g hieq /home/hieq/hieq-edge /home/hieq/hieq-telemetry
# 源码/模型/脚本放到 /home/hieq/hieq-edge，chown -R hieq:hieq
cd /home/hieq/hieq-edge
gcc -O2 -Wall -Wextra -o /usr/local/bin/hieq_edge_infer hieq_edge_infer.c
chown root:root /usr/local/bin/hieq_edge_infer
chmod 4755 /usr/local/bin/hieq_edge_infer
install -m 644 hieq-edge-watch.service /etc/systemd/system/hieq-edge-watch.service
install -o hieq -g hieq -m 600 hieq-edge.env.example /home/hieq/hieq-edge/hieq-edge.env
systemctl daemon-reload
systemctl restart hieq-edge-watch
```

Token 放在 `/home/hieq/hieq-telemetry.env`（`TELEMETRY_TOKEN`，与网站 `/api/telemetry` 共用）。
`hieq-edge-watch.service` 以 `User=hieq` 运行，并加载 telemetry env。

## TF 日志格式

`/mnt/tf/hieq-edge/traffic-YYYYMMDD.jsonl`，每天第一行是 meta，之后每分钟一行
`kind:"risk"`：

```json
{"t":1798248780,"at":"2026-12-26T09:33:00+0800","kind":"risk",
 "x":"<48 字节特征的 base64>","traffic":{"v":120,"b":360,"p":60,"tm":360,"sh":3,"tc":1},
 "cls":2,"name":"bot_scan","risk":1,"logits":[-17292,1997,16082,851],"conf":1.0,
 "hw":{"ms":0.7,"npu":{"cyc":75987,"mac":96,"op":294912},
       "mb":{"jobs":26,"new":2,"ack":"0x600d0001","st":5},"hh":"30b8bc02"}}
```

无告警、无自动处置；TF 文件属主设为 `hieq`，网页 TF 页（SSH 默认 `hieq`）可直接查看。
