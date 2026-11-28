import uvicorn
if __name__ == "__main__":
    print("BugFixer running at http://127.0.0.1:8000")
    uvicorn.run("bugfixer.app:app", host="127.0.0.1", port=8000)
