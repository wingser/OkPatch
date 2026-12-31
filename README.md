# OkPatch（补丁维护）

OkPatch 是面板实际执行的一键补丁仓库；上游 `addasx233/JDOOOK` 只保存明文解密副本（`_decrypted/`）和密文订阅（`_payload/`），不再维护补丁代码。

## 面板接入

- 仓库：`https://github.com/wingser/OkPatch.git`（本地面板检出：`D:/Program Files/daidai-panel-windows-amd64/Dumb-Panel/scripts/OkPatch`）
- 面板 hook：`Dumb-Panel\scripts\patch_payload.py` 为入口，实际逻辑在 `OkPatch\patch_payload.py`
- 基线：`OkPatch\baseline\account_common.py`，随上游 JDOOOK 的 `account_common.py` 更新，必须同步刷新，否则 hook 会报 `account_common.py 与基线不一致` 并跳过全部补丁
- 邀请码配置：`OkPatch\patch_invite_codes.json`
- 运行日志：`OkPatch\patch_payload.log`，成功以 `=== END OK ===` 结束
- 测试：`OkPatch\test_patch.py`

每次上游 `_payload/account_common.py.bin` 变化后，要同时更新 OkPatch 的 baseline 并在 OkPatch 仓库提交。上游 JDOOOK 的 `sync_decrypted.ps1` 只负责解密并同步明文脚本，已去掉补丁目录镜像逻辑；`wingser-jd/jd-233/jd_patch/` 下的旧副本只是历史遗留，面板不读，裁剪时会跳过。

## CK 判活的排障结论（2026-12-11）

`check_login` 用 `plogin.m.jd.com/cgi-bin/ml/islogin`，`islogin != "1"` 就判失效并禁用账号。排查"有效 CK 被禁用"时先用面板 `daidai.db` 里启用的 JD_COOKIE 原样请求这个接口，再用 `api.m.jd.com` 的 `userInfo` 交叉验证。实测中 `islogin:"0"` 与 `me-api retcode:1001` 同时出现，说明是京东侧登录态变化；若两者不一致，才考虑 islogin 接口临时异常或设备信息不匹配。不要先改 fanout：面板里 6 条 JD_COOKIE 是独立变量，没有 `&&`，按 `&` 拼接后 `_cookie_pieces` 能完整拆成 6 条，末尾分号会被 `split_cookies` 补回。
