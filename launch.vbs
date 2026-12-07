Option Explicit

Dim shell, fso, folder, scriptPath, runtimeDir
Dim candidates, flags, command, extraArgs, arg, i
Dim waitForExit, exitCode, errorNumber, errorText, launched
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
scriptPath = fso.BuildPath(folder, "osd_tool.py")

If Not fso.FileExists(scriptPath) Then
    MsgBox "The main program osd_tool.py was not found.", 16, "OSD Tool"
    WScript.Quit 1
End If

shell.CurrentDirectory = folder
runtimeDir = shell.ExpandEnvironmentStrings("%USERPROFILE%\.local\share\TeleAgent\runtimes\python")
candidates = Array(runtimeDir & "\pythonw.exe", runtimeDir & "\python.exe", "pyw.exe", "py.exe", "pythonw.exe", "python.exe")
flags = Array("", "", "-3", "-3", "", "")
extraArgs = ""
waitForExit = False
For Each arg In WScript.Arguments
    If CStr(arg) = "--ui-smoke-test" Then
        extraArgs = extraArgs & " --ui-smoke-test"
        waitForExit = True
    End If
Next

launched = False
exitCode = 0
errorText = ""
For i = 0 To UBound(candidates)
    If InStr(candidates(i), "\") = 0 Or fso.FileExists(candidates(i)) Then
        command = Chr(34) & candidates(i) & Chr(34)
        If flags(i) <> "" Then command = command & " " & flags(i)
        command = command & " " & Chr(34) & scriptPath & Chr(34) & extraArgs
        Err.Clear
        On Error Resume Next
        exitCode = shell.Run(command, 0, waitForExit)
        errorNumber = Err.Number
        errorText = Err.Description
        On Error GoTo 0
        If errorNumber = 0 Then
            launched = True
            Exit For
        End If
    End If
Next

If Not launched Then
    MsgBox "Python 3 with tkinter could not be started. " & errorText, 16, "OSD Tool"
    WScript.Quit 2
End If

If waitForExit Then
    If InStr(1, WScript.FullName, "cscript.exe", 1) > 0 Then
        If exitCode = 0 Then
            WScript.Echo "LAUNCHER_UI_SMOKE_TEST_OK"
        Else
            WScript.Echo "LAUNCHER_UI_SMOKE_TEST_FAILED"
        End If
    End If
    WScript.Quit exitCode
End If
