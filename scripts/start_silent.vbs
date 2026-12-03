' 无黑框后台静默启动飞书知识库守护服务
' 如需开机自启：Win+R 输入 shell:startup 后，将本文件快捷方式放入即可
Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = rootDir
ws.Environment("Process")("PYTHONPATH") = rootDir & "\src"
ws.Run """" & rootDir & "\.venv\Scripts\pythonw.exe"" -m kb_daemon.main", 0, False
