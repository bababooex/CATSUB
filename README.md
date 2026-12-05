# **CATSUB**


## User menu
| Menu option | Purpose |
|---|---|
| 0. Capture (rxraw) -> .sub | Default rx raw mode, captures raw data on set modulation and frequency, not limited by buffer size |
| 1. Capture (recraw, single trigger) -> .sub | Single trigger mode, good for short bursts and slow protocols |
| 2. Import hex dump -> .sub | Tries to convert existing hex dump from cc1101-tool, needs step, what was used for capture |
| 3. Replay .sub | Replays .sub files exactly as they were saved (uses json config file with exact capture data, otherwise from settings) |
| 4. Calibrate timing | Timing calibration, recommended for automotive protocols, differs on ASK and FSK and per protocol |
| 5. Decode with KAT | Allows to decode saved .sub files with KAT, needs path to KAT binary to work |
| 6. Settings | Global converter settings, more info below |
| 7. Quit | Same as cancel, exits program |

### Settings
- Baud rate - this needs to match baud rate of cc1101-tool, higher speeds are recommended (for me, with 8 MHz external crystal 250000 baud is optimal)                      - Frequency - global frequency configuration, makes this default selected before receiving, you can change it directly before recording too
- Preset - global preset (modulation) configuration, makes this default selected before receiving, you can change it directly before recording too                          - rxraw step - sets sampling step, differs by modulation (ASK/FSK)                              
- firmware overhead - different trimmed value for every board, calibrated via calibration option in menu, differs by preset                                          
- TX overhead trim - global recalibration of replay speed, usually does not need change, leave at 0                                         
- Buffer - size for recraw buffer, default for arduino nano                                
- Frame gap - selects gap between frames, leave also at default, only required for more precision                                                     
- Press countdown - cli countdown before capturing starts, applies to recraw and rxraw
- KAT binary - sets path to KAT binary, for decoding and emulating signals
- Work directory - sets data save directory, leave at default                                                       
- Denoise before export - turns on denoiser, this basically merges lone us pulses together                                                     
- Denoise threshold - sets the merging, rxraw step * N samples
- Back - go back to menu

## How to use the tool?
I highly recommend calibration first, if you plan to capture automotive protocols. Otherwise, you may never get successfull decode at all. For slower static protocols, like Princeton etc. is calibration not needed. This is done separately for ASK and FSK, with overhead made for each preset.
Guide for calibration is in the tool gui directly. 
