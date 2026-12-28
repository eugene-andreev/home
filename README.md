**Start Emulator**

```sh
# Auto-discover via mDNS (wrapper must be running)
python solakon_emulator.py

# Skip mDNS, target the wrapper directly
python solakon_emulator.py --ip 192.168.1.100

# Faster polling for testing
python solakon_emulator.py --ip 192.168.1.100 --interval 2
```
