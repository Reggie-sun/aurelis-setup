# Platform Model Directory

所有账户使用 [model-catalog.json](model-catalog.json) 的 ID、名称和公开能力。每个模型维护一次。目录只允许公开字段，不含上游、账号、价格、凭据和客户信息。标注的协议是公布的能力范围，不代表每个来源均通过实测。未声明的能力保持未知。

企业授权文件仅通过 model_ids 引用 ID。原有 personal-unified-models.json 文件名为旧版兼容路径。个人按量的可用 ID 仍从 New API 获取，按授权和可用服务过滤。新增公开定义不创建供应和价格。变更实际路由与能力需要独立完成模型准入。

在 deploy 下使用以下命令生成新目录，保留运行中目录及其开关。已有专线发布时传入现有正式公开绑定，核对设备地址、启用标志和授权 ID，不能用初装示例覆盖。

```sh
python3 catalog/registry.py --out /tmp/aurelis-catalog-next company-egress/personal-unified-models.json
python3 -m unittest discover -s catalog -p test_registry.py
```

门户从发布目录提供 /model-catalog.json。/subscription-models.json 和 /subscription-catalogs/<id>.json 是旧入口的兼容结果。新 API 网关使用补丁 0142 和 new-api/compose.catalog.example.yaml 挂载同一文件。更新文件后按发布流程重建使用文件绑定挂载的实例并回读摘要。统一助手构建时内置经过校验的公开快照。对比已解包的 Windows 与 Linux 快照、门户和后端读取文件的摘要。新包上线前完成授权差异和清理回归。
