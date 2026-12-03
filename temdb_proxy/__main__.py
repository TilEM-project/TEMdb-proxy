import uvicorn


def main() -> None:
    uvicorn.run("temdb_proxy.app:app", host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
