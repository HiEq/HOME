' Start the HiEQ SSH bridge without a visible console window.
' Used by the Windows logon auto-start entry (HKCU Run -> HiEQSSHBridge).
Option Explicit
Dim sh, fso, base, nodeExe, logDir, logFile, cmd, q
q = Chr(34)
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

base = fso.GetParentFolderName(WScript.ScriptFullName)
nodeExe = "C:\Program Files\nodejs\node.exe"
If Not fso.FileExists(nodeExe) Then nodeExe = "node.exe"

logDir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\Temp\opencode")
If Not fso.FolderExists(logDir) Then
  On Error Resume Next
  fso.CreateFolder logDir
  On Error GoTo 0
End If
logFile = logDir & "\bridge.out.log"

sh.CurrentDirectory = base
' cmd.exe /c ""node.exe" "server.js" >> "bridge.out.log" 2>&1"
cmd = "cmd.exe /c " & q & q & nodeExe & q & " " & q & base & "\server.js" & q & _
      " >> " & q & logFile & q & " 2>&1" & q
sh.Run cmd, 0, False
