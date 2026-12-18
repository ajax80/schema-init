if [[ "$kiwi_profiles" == *"Live"* ]]; then
    SCHEMA_IMAGE_BUILD=1 /usr/bin/schema-migrate --image || exit 1
fi
