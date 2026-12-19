#!/usr/bin/env python3
"""YouTube Akış Okuyucu başlatıcı."""
import sys

if __name__ == "__main__":
    if "--update" in sys.argv[1:]:
        # Qt'yi yüklemeden: kurulumun Python ortamı bozuk olsa da güncellenebilsin.
        from ytrss.updater import run

        raise SystemExit(run(sys.argv[1:]))
    from ytrss.main import main

    raise SystemExit(main())

