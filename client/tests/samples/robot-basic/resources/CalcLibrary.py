import subprocess


class CalcLibrary:
    def add(self, a, b):
        return int(a) + int(b)

    def divide(self, a, b):
        return int(a) / int(b)

    def start_child_holding_output(self):
        """A child that inherits Robot's stdout and outlives it unless it is stopped too."""
        subprocess.Popen(["sleep", "600"])
