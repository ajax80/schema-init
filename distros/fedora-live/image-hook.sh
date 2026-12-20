if [[ "$kiwi_profiles" == *"Live"* ]]; then
    SCHEMA_IMAGE_BUILD=1 /usr/bin/schema-migrate --image || exit 1
    # Built on btrfs, F44's grub2-mkconfig saves the build directory as blsdir. An
    # install copies it, and its GRUB then finds no entries.
    grub2-editenv - unset blsdir || exit 1
fi
