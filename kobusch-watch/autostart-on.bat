@echo off
schtasks /Create /TN "KobuschWatch" /TR "\"%~dp0start.bat\"" /SC ONLOGON /RL LIMITED /F
echo Kobusch Watch will now start when you log on.
pause
