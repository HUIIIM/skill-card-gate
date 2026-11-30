# skill-card-gate

[English](README.md) · 简体中文

信息流技能卡的开放规格和参考闸门。每张卡片自带权限声明，卡片要对外发送的内容，必须等人批准了这一条具体请求才会发出。面向卡片作者，以及要接入第三方卡片的信息流平台。

| | |
|---|---|
| 状态 | early：参考实现，不是加固过的安全控制（见 [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md)） |
| 部署 | 库和命令行；Python 3.10+，运行时只用标准库 |
| 演示 | 未部署；`cards/weekly-digest/run_card.py` 在本地跑完整流程 |
| 接口 | Python API、命令行（`python -m gate`）、卡片清单的 JSON Schema |
| 许可证 | MIT（[LICENSE](LICENSE)、[NOTICE](NOTICE)） |
| 联系 | 安全问题见 [SECURITY.md](SECURITY.md) · 产品见 [vertciti.com](https://vertciti.com) |

卡片运行在信息流的沙箱里。沙箱管的是代码能运行什么，本规格管的是什么能离开系统。这是两个不同的问题，信息流平台通常只解决了前一个。

## 规则

- **按效果分级**：清单 `card.json` 声明卡片可能调用的每个工具，每个工具只定一个级别。`read` 是查看，`draft` 是只留在本地的准备，`send` 是任何离开系统、或以用户名义面对他人的动作。
- **send 不直接执行**：send 级调用只会记成一条待批请求，卡片拿到的是回执，不是结果。
- **审批两步走**：审批人先用 `show` 看到完整内容、哈希和请求时长，隐藏字符和同形字会被标出；再用 `approve --confirm <哈希前8位>` 批准。
- **只执行一次**：批准后的请求在存储锁下认领执行，重复执行或并发执行都会被拒；执行失败不重试。请求 24 小时后过期，最多 100 条同时等待。
- **未声明即拒绝**：清单里没有的工具没有默认级别。清单缺失或损坏时一律拒绝；存储链断裂时，所有发送都会被阻止。

## 快速开始

```
python spec/validate_card.py cards/weekly-digest/card.json   # 按规格校验卡片
python cards/weekly-digest/run_card.py                       # 看一次发送被拦下
python -m gate --store cards/weekly-digest/card_store.jsonl --key-file <主机密钥> keygen   # 一次性生成审批密钥（存放在卡片读不到的位置）
python -m gate --store cards/weekly-digest/card_store.jsonl list                  # 列出待批请求
python -m gate --store cards/weekly-digest/card_store.jsonl show <id>             # 查看完整请求
python -m gate --store cards/weekly-digest/card_store.jsonl --key-file <主机密钥> approve <id> --by 你 --confirm <哈希前8位>
python cards/weekly-digest/run_card.py execute <id> --key-file <主机密钥>   # 执行，只发一次；只认主机密钥签名的批准
```

## 局限

- **同进程绕过**：卡片和闸门在同一进程里时，卡片能绕过闸门。宿主必须把卡片放进独立的进程或沙箱，只交给它 `card_capability()`。
- **read 不审批**：read 级工具不经审批就执行，所以凡是会对外传数据的工具都要定为 send。
- **无密钥即关闭**：没有主机密钥的闸门默认只能收请求、list、show、deny，不能批准也不能执行。要无签名运行，必须显式传 `allow_unsigned=True`；这时有存储写权限的人能追加伪造的批准，只适合测试和单进程演示。
- **截尾**：截掉最新几行要靠外部锚点才能发现。

完整说明见英文 [README.md](README.md)。产品一页纸见 [docs/PRODUCT.md](docs/PRODUCT.md)。

由 [vertciti](https://vertciti.com) 构建。
