import os
import shutil

def detect_browser(browser_name="firefox"):
    if browser_name.lower() != "firefox":
        return None

    executable = "firefox.exe"

    program_files = os.environ.get("PROGRAMFILES")
    program_files_x86 = os.environ.get("PROGRAMFILES(X86)")
    local_app_data = os.environ.get("LOCALAPPDATA")

    possible_paths = []
    
    if program_files:
        possible_paths.append(os.path.join(program_files, "Mozilla Firefox", executable))
    if program_files_x86:
        possible_paths.append(os.path.join(program_files_x86, "Mozilla Firefox", executable))
    if local_app_data:
        possible_paths.append(os.path.join(local_app_data, "Mozilla Firefox", executable))

    for path in possible_paths:
        if os.path.isfile(path):
            return path

    which_path = shutil.which(executable)
    if which_path:
        return which_path

    # Advanced fallback for common exact paths 
    common_paths = [
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ]
    
    for p in common_paths:
        if os.path.isfile(p):
            return p

    return None
