#!/bin/bash
# Στρέφει το θυροτηλέφωνο στον host που τρέχει τη γέφυρα, μέσω FTP.
# Φτιάξε πρώτα ένα backup του αρχικού sipcfg.cfg. Μετά ΕΠΑΝΕΚΚΙΝΗΣΗ του θυροτηλεφώνου.
HOST=THIS_HOST_IP          # IP του Mac/Pi που τρέχει τη γέφυρα
DEV=INTERCOM_IP            # IP του θυροτηλεφώνου
SRC=./sipcfg-backup.cfg    # αντίγραφο του αρχικού (με τις εργοστασιακές/cloud IP)
NEW=./sipcfg-new.cfg
sed -E "/^\[(server|serverIp|VTK_AUTO_REG_SERVER_IPADD1|VTK_AUTO_REG_SERVER_IPADD2|VTK_AUTO_REG_SERVER_IP1|VTK_AUTO_REG_SERVER_IP2)\]/ s/[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/$HOST/" "$SRC" > "$NEW"
curl -s -m 20 -T "$NEW" -u root: "ftp://$DEV/mnt/nand1-2/Settings/sipcfg.cfg" && echo "uploaded — reboot the panel"
