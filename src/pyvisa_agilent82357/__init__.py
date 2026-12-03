"""Agilent 82357A and 82357B USB/GPIB adapters in user space, on pyusb, as
a pyvisa backend: `pyvisa.ResourceManager("@agilent82357")`.  highlevel
is the backend; adapter is the adapters' USB side and protocol; cli is
the agilent_82357 command."""

from pyvisa_agilent82357.highlevel import Agilent82357Library

# What pyvisa looks for in a package named pyvisa_<backend>.
WRAPPER_CLASS = Agilent82357Library
