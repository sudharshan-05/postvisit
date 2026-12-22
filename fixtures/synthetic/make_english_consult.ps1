# Builds a SYNTHETIC English doctor-patient consultation WAV with the offline
# Windows voices. No real person is recorded. Usage:
#   powershell -File fixtures/synthetic/make_english_consult.ps1
# Output: fixtures/synthetic/english_consult_01.wav (16 kHz, 16-bit, mono)
# DOCTOR lines use "Microsoft David Desktop", PATIENT lines "Microsoft Zira Desktop".

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Speech

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $here "english_consult_01.txt"
$out = Join-Path $here "english_consult_01.wav"

$voices = @{ "DOCTOR" = "Microsoft David Desktop"; "PATIENT" = "Microsoft Zira Desktop" }

$pb = New-Object System.Speech.Synthesis.PromptBuilder
foreach ($line in Get-Content -Encoding UTF8 $script) {
    if ($line -notmatch "^(DOCTOR|PATIENT):\s*(.+)$") { continue }
    $pb.StartVoice($voices[$Matches[1]])
    $pb.AppendText($Matches[2])
    $pb.EndVoice()
    $pb.AppendBreak([TimeSpan]::FromMilliseconds(700))
}

$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$synth.SetOutputToWaveFile($out, $fmt)
$synth.Speak($pb)
$synth.Dispose()
Write-Output "Wrote $out"
