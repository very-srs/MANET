# >>> MANET EMBEDDED PKI >>>
case $- in *x*) pki_xtrace=1 ;; *) pki_xtrace=0 ;; esac
{ set +x; } 2>/dev/null
if ! (
    umask 077
    pki_parent=/etc/manet
    pki_dest=$pki_parent/tak-pki
    install -d -m 755 "$pki_parent" || exit 1
    pki_stage=$(mktemp -d "$pki_parent/.tak-pki.XXXXXXXX") || exit 1
    trap 'rm -rf -- "$pki_stage"' EXIT
    while read -r pki_name pki_encoded; do
        case "$pki_name" in
            mesh-id|radio-id|root.pem|issuer.pem|issuer.key|ots-host|ots-bundle.sha256|ots-server.pem|ots-server.key) ;;
            *) exit 1 ;;
        esac
        test ! -e "$pki_stage/$pki_name" || exit 1
        printf '%s' "$pki_encoded" | base64 -d > "$pki_stage/$pki_name" || exit 1
    done <<'MANET_PKI_FILES'
__MANET_PKI_FILES__
MANET_PKI_FILES
    pki_files=(mesh-id radio-id root.pem issuer.pem issuer.key)
    pki_ots_files=(ots-host ots-bundle.sha256 ots-server.pem ots-server.key)
    for pki_name in "${pki_ots_files[@]}"; do
        if [ -e "$pki_stage/$pki_name" ]; then
            pki_files+=("${pki_ots_files[@]}")
            break
        fi
    done
    for pki_name in "${pki_files[@]}"; do
        test -s "$pki_stage/$pki_name" || exit 1
    done
    if [ -e "$pki_dest" ] || [ -L "$pki_dest" ]; then
        test -d "$pki_dest" && test ! -L "$pki_dest" || exit 1
        for pki_name in "${pki_files[@]}"; do
            test ! -L "$pki_dest/$pki_name" || exit 1
            cmp -s "$pki_stage/$pki_name" "$pki_dest/$pki_name" || exit 1
        done
    else
        mv -T -- "$pki_stage" "$pki_dest" || exit 1
    fi
    chmod 700 "$pki_dest" || exit 1
    for pki_name in "${pki_files[@]}"; do chmod 600 "$pki_dest/$pki_name" || exit 1; done
    sync -f "$pki_dest" || exit 1

    # Replace the on-disk script after the credentials are durable. Bash keeps
    # reading the already-open script, so this does not interrupt first boot.
    sed -i '0,/^# <<< MANET EMBEDDED PKI <<<$/{ /^# >>> MANET EMBEDDED PKI >>>$/,/^# <<< MANET EMBEDDED PKI <<<$/d; }' "${BASH_SOURCE[0]}" || exit 1
    sync -f "${BASH_SOURCE[0]}"
); then
    echo 'ERROR: could not install or clear the staged mesh PKI.' >&2
    exit 1
fi
if [ "$pki_xtrace" = 1 ]; then
    unset pki_xtrace
    set -x
else
    unset pki_xtrace
fi
# <<< MANET EMBEDDED PKI <<<
