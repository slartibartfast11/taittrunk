"""Survey the configured frequencies once, in order."""
from monitor import main

if __name__ == "__main__":
    try:
        main(survey=True)
    except KeyboardInterrupt:
        pass
