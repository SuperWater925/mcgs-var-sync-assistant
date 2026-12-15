# 参与工程桥接开发

本目录是昆仑通态变量同步助手（`mcgs-var-sync-assistant`）的 `mcgs-engineering` 纯源码版。

1. 先读 [SKILL.md](SKILL.md) 和对应驱动说明。注明目标软件版本、工程格式、复现步骤和预期结果。
2. 使用合成数据补充回归用例。保留对象 ID、未改动字段及原有绑定。涉及写入时，检查源工程校验值和输出副本的实际差异。
3. 不要提交工程文件、符号缓存、连接记录、运行日志和本机路径。仓库只保留源码、接口声明和构建所需的校验值，不附工程模板、现场快照或运行时。
4. 在本目录执行以下维护命令，检查清单变化和公开内容审查结果。

```powershell
python -B scripts/check_repository.py --update-manifest
python -B scripts/audit_public_content.py
```

提交说明中分开列出自动检查、原厂检查和未验证项。

本目录采用 GNU AGPL-3.0（`AGPL-3.0-only`），见 [LICENSE](LICENSE)。保留[第三方适配器来源和许可](assets/pro-3.5-cli/THIRD_PARTY_LICENSE.txt)。
