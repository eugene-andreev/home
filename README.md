**Install script**

```sh
sudo ./install.sh script.py → User=user (or whoever called sudo) is added
sudo -i then ./install.sh script.py (no SUDO_USER) → User= line is omitted, runs as root
```

**Start Emulator**

```sh
# Auto-discover via mDNS (wrapper must be running)
python solakon_emulator.py

# Skip mDNS, target the wrapper directly
python solakon_emulator.py --ip 192.168.1.100

# Faster polling for testing
python solakon_emulator.py --ip 192.168.1.100 --interval 2
```
