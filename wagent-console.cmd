@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
call ".venv\Scripts\activate.bat"
cls
echo.
echo   wagent console  --  type "wagent --help" for all commands
echo   ------------------------------------------------------------
echo     wagent ui                     open the graphical window
echo     wagent add "D:\book.pdf"      import a PDF
echo     wagent books                  list imported books
echo     wagent search "keyword"       retrieval only, no API cost
echo     wagent ask "question"         Q^&A with page citations
echo     wagent write "topic"          write an article
echo.
cmd /k
