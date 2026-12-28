#!/bin/sh
# Run from a reviewed release on Ubuntu 24.04 amd64. The Flask service runs as www.
set -eu
cd "$(dirname "$0")"
base=/opt/urp-lab-word
jail=$base/root
/usr/bin/python3.12 -I -B -c 'import defusedxml.ElementTree, olefile'
test -x /usr/lib/libreoffice/program/soffice.bin
command -v pdftotext >/dev/null
command -v pdffonts >/dev/null
getent passwd www >/dev/null
install -d -m 0755 "$base" "$jail" "$base/services"
if ! test -s "$jail/fonts/FandolFang-Regular.otf"; then
    # Only the FangSong font and its license are needed from Ubuntu's TeX package.
    temp=$(mktemp -d)
    trap 'rm -rf -- "$temp"' EXIT
    chown _apt "$temp"
    (cd "$temp" && apt-get download texlive-lang-chinese)
    install -d -m 0755 "$jail/fonts"
    dpkg-deb --fsys-tarfile "$temp"/texlive-lang-chinese_*_all.deb |
        tar -xf - -C "$jail/fonts" --no-same-owner --transform='s@.*/@@' \
        ./usr/share/texlive/texmf-dist/fonts/opentype/public/fandol/FandolFang-Regular.otf \
        ./usr/share/doc/texlive-doc/fonts/fandol/COPYING.gz ./usr/share/doc/texlive-doc/fonts/fandol/README
fi
install -m 0644 converter.py fonts.conf "$jail/"
install -m 0644 smoke.py "$base/"
for dir in lib lib64 bin; do
    test -L "$jail/$dir" || ln -s "usr/$dir" "$jail/$dir"
done
install -m 0644 ../../services/lab_word_queue.py ../../services/lab_word_worker.py "$base/services/"
touch "$base/services/__init__.py"
install -m 0644 urp-lab-word.socket urp-lab-word.service urp-lab-word-queue.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now urp-lab-word.socket
systemctl enable urp-lab-word-queue.service
systemctl restart urp-lab-word-queue.service
systemctl is-active urp-lab-word.socket
systemctl is-active urp-lab-word-queue.service
cd "$base"
runuser -u www -- /usr/bin/python3 -B -m smoke
