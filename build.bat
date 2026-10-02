@echo off
pip install -r requirements.txt
pyinstaller --onefile --windowed --name CryztalCraftLauncher --collect-all customtkinter --add-data "assets;assets" --add-data "config.json;." launcher.py
copy /Y config.json dist\config.json
xcopy /E /I /Y assets dist\assets
echo.
echo Listo: distribuye la carpeta dist (exe + config.json + assets).
echo Puedes cambiar el fondo reemplazando dist\assets\background.jpg sin recompilar.
pause
