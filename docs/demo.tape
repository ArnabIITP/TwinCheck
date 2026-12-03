Output docs/assets/twincheck-demo.gif
Set Shell "bash"
Set FontSize 18
Set Width 1100
Set Height 650
Set Theme "Catppuccin Mocha"
Set PlaybackSpeed 1.0
Hide
Type "python -m pip install -e ."
Enter
Sleep 2s
Show
Type "twincheck demo --output reports/demo.json --html reports/demo.html"
Enter
Sleep 5s
Type "twincheck verify reports/demo.json --agent-json"
Enter
Sleep 3s
Type "twincheck export --format pytest reports/demo.json --output reports/test_regression.py"
Enter
Sleep 3s
Type "twincheck --version"
Enter
Sleep 2s
