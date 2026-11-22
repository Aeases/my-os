#!/usr/bin/env bash

# Tell this script to exit if there are any errors.
# You should have this in every custom script, to ensure that your completed
# builds actually ran successfully without any errors!
set -oue pipefail

WORK=$(mktemp -d)
cd "$WORK"

get() { # get <url> <sha256> <file>
  curl -fsSL -o "$3" "$1"
  echo "$2  $3" | sha256sum -c -
}

# wayscriber
get https://github.com/devmobasa/wayscriber/releases/download/v0.9.25/wayscriber-x86_64.rpm \
    ce1d412a7a03d91eb6917942ba9a42048a2f4bbac0f9c1f395f47e4247493ba0 wayscriber-x86_64.rpm
dnf -y install --nogpgcheck ./wayscriber-x86_64.rpm # unsigned upstream RPM; checksum verified above

# Appimage thumbnailer
get https://github.com/kem-a/appimage-thumbnailer/releases/download/v4.1.1/appimage-thumbnailer-v4.1.1-1.x86_64.rpm \
    c249b93ed422be6348c5f162c640ef1cf02f00a26d5afe014c3685122ca7c050 appimage-thumbnailer.rpm
dnf -y install --nogpgcheck ./appimage-thumbnailer.rpm # unsigned upstream RPM; checksum verified above

install -d /usr/lib64/ladspa
ln -s ../../lib/ladspa/libdeep_filter_ladspa.so /usr/lib64/ladspa/libdeep_filter_ladspa.so

# JetBrainsMonoNL Nerd Font
get https://github.com/ryanoasis/nerd-fonts/releases/download/v3.5.1/JetBrainsMono.tar.xz \
    04d5e8f903693f9dd13e16f867e994834e681eb3c72c0d337a770dcda09010cf JetBrainsMono.tar.xz
mkdir jetbrains-mono && tar -xJf JetBrainsMono.tar.xz -C jetbrains-mono
install -Dm644 jetbrains-mono/JetBrainsMonoNLNerdFont-*.ttf -t /usr/share/fonts/jetbrains-mono-nl-nerd-font
install -Dm644 jetbrains-mono/OFL.txt -t /usr/share/licenses/jetbrains-mono-nl-nerd-font
fc-cache -f /usr/share/fonts/jetbrains-mono-nl-nerd-font

cd /
rm -rf "$WORK"
