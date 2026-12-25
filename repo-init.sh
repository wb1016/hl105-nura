git submodule update --init --recursive
git clone https://github.com/wb1016/nura-device-homelearn-hl105.git pmaports/device/testing/device-homelearn-hl105
git clone https://github.com/wb1016/nura-linux-homelearn-hl105.git pmaports/device/testing/linux-homelearn-hl105
wget https://github.com/wb1016/twrp_device_rockchip_hl105/releases/download/6.0.1-20261213/recovery.img.xz
xz -d recovery.img.xz
mv recovery.img twrp_hl105.img
