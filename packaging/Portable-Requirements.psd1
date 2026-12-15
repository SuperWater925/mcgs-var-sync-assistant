# 便携包、体检与验收共用的数据。构建和校验均不从发行清单推断必需项。
@{
    LicenseSha256 = '8486A10C4393CEE1C25392769DDD3B2D6C242D6EC7928E1414EFFF7DFB2F07EF'
    CollectorSha256 = 'DFD18EB10510BB24E46E3618E1F384CE05ED04BE17698FF5EEA021AE223E697A'
    AppExeSha256 = 'FDEB2A6BBD24B2E63A3C66AF5589195513810EC68F40EC1B9B25F3FA79CD6BF6'
    AppSha256 = '65DAA9CB73BEB0935A684D2612834C3FB58669570B605DA8D7ADF9AD9C159E3F'
    StandaloneAppSha256 = '51E2CBB43D793B07CE8C8FEFDB6EEAA37BD40FF81DDE5C3E28E0A56D3350C277'
    # 按相对路径的序数排序，逐行拼接 路径 + TAB + SHA-256 大写十六进制 + LF，再对 UTF-8 求摘要。
    # 包含许可、语言资源、桥接源码、原始清单与生成的相对路径指针。
    DesktopTree = @{ Count = 465; Sha256 = '4EA2DC5B1798FEE63450C56A730F62E53A448FD4B16422C7D05619B9F560C127' }
    PythonTree = @{ Count = 221; Sha256 = 'A2DB6B12D8CCE7D59FA24C49E3D7B9DD44A482CFA4F87EA0E104942B9A60E32D' }
    ProManifestSha256 = 'A105299430A3D350425BF3D8362931EEDF55C655C93E40E2BDF140A5DD7D7940'
    BridgeTree = @{ Count = 319; Sha256 = '20769D926108F24F95E3212EA0217F363D528123AB5548E04EB84C78A6BE6F6C' }
    Launchers = @('启动-昆仑通态变量同步助手.cmd','停止-昆仑通态变量同步助手.cmd','环境体检-Doctor.cmd','安装桌面快捷方式.cmd')
    AppInterfaceMarkers = @('EngineLauncher','ResolvePython','CreateStartInfo','EnsureLocalServiceConnectedAsync','WaitForHealthAsync','ReadErrorTailAsync','IsConnectionRefused',
        'InspectPlcCpusAsync', 'GetDriversAsync', 'InspectHmiDevicesAsync', 'get_HmiDriver', 'ExecutionBadge',
        'get_SystemNotificationsEnabled', 'set_SystemNotificationsEnabled', 'ToggleSystemNotifications',
        'get_AlwaysOnTop', 'set_AlwaysOnTop', 'ToggleAlwaysOnTop', 'add_AlwaysOnTopClicked', 'set_Topmost')
    # 引擎启动参数、托盘文案和持久化名称位于 DLL 的 UTF-16LE 常量中。
    AppStringMarkers = @('runtime','python','python.exe','\Microsoft\WindowsApps\python.exe','-B','-X','utf8','-m','engine.cli','serve','--port',
        '弹出系统消息', 'system_notifications_enabled', 'ui-settings.json', '窗口置顶', 'always_on_top')
    # 这些文字位于 Release DLL 的嵌入式界面资源中，用 UTF-8 读取。
    AppWordingMarkers = @(
        '同步 PLC 和触摸屏变量'
        '识别已有变量'
        '仅对比查看'
        '立即同步'
        '变量对比'
        '同步记录与恢复'
        '诊断信息'
        '正在读取工程列表'
        '系统消息提醒'
        '窗口置顶'
    )
    RequiredEngineModules = @(
        'engine/__init__.py'
        'engine/bridge_paths.py'
        'engine/cli.py'
        'engine/server.py'

        'engine/adapters/__init__.py'

        'engine/adapters/hmi/__init__.py'
        'engine/adapters/hmi/auto_route.py'
        'engine/adapters/hmi/base.py'
        'engine/adapters/hmi/driver_registry.py'
        'engine/adapters/hmi/g2_daemon.py'
        'engine/adapters/hmi/G2SymbolProbe.cs'
        'engine/adapters/hmi/jet_inventory.py'
        'engine/adapters/hmi/mcgs_pro.py'
        'engine/adapters/hmi/mcgs_pro_bridge.py'
        'engine/adapters/hmi/mcgs_pro_comments.py'
        'engine/adapters/hmi/mcgs_stu.py'
        'engine/adapters/hmi/mcgs_stu_batch.py'
        'engine/adapters/hmi/mcgs_stu_bridge.py'
        'engine/adapters/hmi/mcgs_stu_cleanup.py'
        'engine/adapters/hmi/mcgs_stu_freetag.py'
        'engine/adapters/hmi/native_aliases.py'
        'engine/adapters/hmi/readonly_inventory.py'
        'engine/adapters/hmi/s7_cache.py'
        'engine/adapters/hmi/stu_bindings.py'
        'engine/adapters/hmi/stu_catalog_guard.py'
        'engine/adapters/hmi/stu_comment_proof.py'
        'engine/adapters/hmi/stu_comments.py'
        'engine/adapters/hmi/stu_daemon.py'
        'engine/adapters/hmi/stu_delete.py'
        'engine/adapters/hmi/stu_delete_capability.py'
        'engine/adapters/hmi/stu_delete_proof.py'
        'engine/adapters/hmi/stu_equivalence.py'
        'engine/adapters/hmi/stu_fast_sync.py'
        'engine/adapters/hmi/stu_inplace.py'
        'engine/adapters/hmi/stu_inventory.py'
        'engine/adapters/hmi/stu_lifecycle.py'
        'engine/adapters/hmi/stu_python.py'
        'engine/adapters/hmi/stu_reindex.py'
        'engine/adapters/hmi/stu_sync_receipts.py'
        'engine/adapters/hmi/stu_updates.py'
        'engine/adapters/hmi/tool_runner.py'

        'engine/adapters/plc/__init__.py'
        'engine/adapters/plc/base.py'
        'engine/adapters/plc/codesys_plcopen.py'
        'engine/adapters/plc/cpu_inspection.py'
        'engine/adapters/plc/inovance_ifa.py'
        'engine/adapters/plc/simaticml.py'
        'engine/adapters/plc/tabular_plc.py'
        'engine/adapters/plc/tia_daemon.py'
        'engine/adapters/plc/tia_portal.py'
        'engine/adapters/plc/variable_comments.py'

        'engine/core/__init__.py'
        'engine/core/comments.py'
        'engine/core/diff_engine.py'
        'engine/core/errors.py'
        'engine/core/execution.py'
        'engine/core/hmi_reference_scanner.py'
        'engine/core/ifa_watcher.py'
        'engine/core/mapping_rules.py'
        'engine/core/naming.py'
        'engine/core/orchestrator.py'
        'engine/core/parallel_scan.py'
        'engine/core/reconciler.py'
        'engine/core/registry_db.py'
        'engine/core/rollback.py'
        'engine/core/stale_mappings.py'
        'engine/core/sync_trace.py'
        'engine/core/unified.py'
        'engine/core/watcher.py'

        'engine/ir/__init__.py'
        'engine/ir/models.py'
    )
}
