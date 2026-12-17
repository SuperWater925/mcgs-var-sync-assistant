# 只声明运行入口和允许分发的源码类型。完整文件清单由每次构建生成。
@{
    Launchers = @('启动-昆仑通态变量同步助手.cmd','停止-昆仑通态变量同步助手.cmd','环境体检-Doctor.cmd','安装桌面快捷方式.cmd')
    EngineEntryPoints = @('engine/cli.py','engine/server.py')
    EngineExtensions = @('.py','.cs','.pyi')
}
