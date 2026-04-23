# StorageMap

A local storage analyzer built with Flask and Vanilla JS for deep searches within your system.

## Quick Start

### Windows
1. Ensure you have Python installed.
2. Double-click `RUN.bat`
3. The script will handle dependencies, manage the virtual environment, and launch the browser automatically.

### Mac / Linux
1. Ensure you have Python 3 installed.
2. Open your terminal and navigate to the StorageMap directory.
3. Set up a virtual environment, install dependencies, and run the app by executing the following commands:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install Flask psutil flask-cors
   python3 app.py
