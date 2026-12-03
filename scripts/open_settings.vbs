' Launch Feishu KB Daemon Configuration Panel silently (no black console window)
Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = rootDir
ws.Environment("Process")("PYTHONPATH") = rootDir & "\src"
ws.Run """" & rootDir & "\.venv\Scripts\pythonw.exe"" -m kb_daemon.config_gui", 1, False
