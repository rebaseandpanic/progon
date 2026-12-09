# The __main__.py of progon.pyz (scripts/build-pyz.sh): progon runs from the image of the archive read here, once,
# so replacing progon.pyz (progon update, the auto-update) cannot break this process (progon/pyzimage.py).
import io
import sys
import zipfile

archive = __loader__.archive
with open(archive, "rb") as file:
    image = file.read()
boot = {"__name__": "progon.pyzimage"}
exec(compile(zipfile.ZipFile(io.BytesIO(image)).read("progon/pyzimage.py"), archive + "/progon/pyzimage.py", "exec"),
     boot)
boot["install"](archive, image)
del archive, image, boot, file

from progon.cli import main  # noqa: E402 (after the image is installed)

# zipapp's own -m entry drops the return value of main(); this one keeps it as the exit code.
sys.exit(main())
