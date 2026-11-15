; ============================================================
;  BAMBI GAG – script template (NO TRAY ICON)
;  Placeholders (__NAME__) are filled in by WindowsGagEngine.
; ============================================================
#Persistent
#SingleInstance Force
#NoTrayIcon
global gagEnabled := false
global lastState := false
global useRemote := __USE_REMOTE__
global remoteUrl := "__REMOTE_URL__"
global targetPrograms := "__TARGET_PROGRAMS__"
global forceEverywhere := __FORCE_EVERYWHERE__
global statusFile := A_Temp . "\BambiBrowser\gag_status.txt"
global stateFile := A_Temp . "\BambiBrowser\gag_state.txt"

FileCreateDir, %A_Temp%\BambiBrowser

if (useRemote) {
    SetTimer, CheckRemoteFlag, 5000
} else {
    gagEnabled := __LOCAL_TOGGLE__
    lastState := gagEnabled
    WriteState()
}

; No tray menu – we hide it completely
UpdateTray()

CheckRemoteFlag:
    UrlDownloadToFile, %remoteUrl%, %statusFile%
    FileRead, raw, %statusFile%
    ; Remove UTF-8 BOM
    raw := RegExReplace(raw, "^\xEF\xBB\xBF")
    ; ============================================================
    ; NOTEPAD.CC FIX: Extract text from <pre> tag
    ; ============================================================
    ; Method 1: Look for <pre>...</pre> content (notepad.cc style)
    preStart := InStr(raw, "<pre")
    if (preStart > 0) {
        ; Find the closing > of the opening <pre> tag
        tagEnd := InStr(raw, ">", , preStart)
        if (tagEnd > 0) {
            preEnd := InStr(raw, "</pre>", , tagEnd)
            if (preEnd > 0) {
                ; Extract everything between > and </pre>
                content := SubStr(raw, tagEnd + 1, preEnd - tagEnd - 1)
                ; Strip any remaining HTML tags from the content
                content := RegExReplace(content, "<[^>]*>", "")
                ; Remove whitespace
                content := RegExReplace(content, "[\r\n\t ]", "")
                if (content = "ON")
                    gagEnabled := true
                else if (content = "OFF")
                    gagEnabled := false
                WriteState()
                UpdateTray()
                return
            }
        }
    }
    ; Method 2: Fallback – strip all HTML tags and look for ON/OFF
    raw := RegExReplace(raw, "<[^>]*>", "")
    raw := RegExReplace(raw, "[\r\n\t ]", "")
    if (raw = "ON")
        gagEnabled := true
    else if (raw = "OFF")
        gagEnabled := false
    WriteState()
    UpdateTray()
return

WriteState() {
    global stateFile
    FileDelete, %stateFile%
    if (gagEnabled)
        FileAppend, ON, %stateFile%
    else
        FileAppend, OFF, %stateFile%
}

UpdateTray() {
    global gagEnabled, lastState
    ; Only play sound if state changed – no tray icon ever shown
    if (gagEnabled != lastState) {
        if (gagEnabled)
            SoundPlay, *64
        else
            SoundPlay, *16
        lastState := gagEnabled
    }
}

ExitScript:
    ExitApp

#If IsGagTargetWindow()
Enter::
    if (!gagEnabled) {
        SendInput {Enter}
        return
    }
    Sleep 80
    SendInput ^a
    Sleep 60
    SendInput ^c
    Sleep 120
    ClipWait, 0.5
    if (ErrorLevel) {
        SendInput {Enter}
        return
    }
    text := Clipboard
    gagged := GagTransform(text)
    SendInput ^a
    Sleep 60
    SendInput {Text}%gagged%
    Sleep 120
    SendInput {Enter}
return
#If

IsGagTargetWindow() {
    global forceEverywhere, targetPrograms
    if (forceEverywhere)
        return true
    WinGet, processName, ProcessName, A
    StringLower, processName, processName
    Loop, Parse, targetPrograms, `,
    {
        if (processName = A_LoopField)
            return true
    }
    return false
}

GagTransform(str) {
    out := ""
    Loop, Parse, str
    {
        c := A_LoopField
        if (c ~= "[a-zA-Z]") {
            Random, idx, 1, 6
            if (idx = 1)
                syll := "mph"
            else if (idx = 2)
                syll := "mmph"
            else if (idx = 3)
                syll := "mh"
            else if (idx = 4)
                syll := "ph"
            else if (idx = 5)
                syll := "mmf"
            else
                syll := "hmmph"
            out .= syll
        } else {
            out .= c
        }
    }
    return out
}
