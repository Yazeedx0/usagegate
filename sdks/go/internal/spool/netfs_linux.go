package spool

import (
	"bufio"
	"os"
	"slices"
	"strings"
)

var networkTypes = []string{
	"nfs", "nfs4", "cifs", "smb3", "smbfs", "fuse.sshfs", "9p", "afs", "ceph", "glusterfs", "fuse.glusterfs",
}

// networkFileSystem returns a warning if dir is on a network mount, where locks and fsync may not
// hold what they promise.
func networkFileSystem(dir string) string {
	mounts, err := os.Open("/proc/self/mountinfo")
	if err != nil {
		return ""
	}
	defer mounts.Close()
	longest, kind := "", ""
	for lines := bufio.NewScanner(mounts); lines.Scan(); {
		mount, source, found := strings.Cut(lines.Text(), " - ")
		fields, types := strings.Fields(mount), strings.Fields(source)
		if !found || len(fields) < 5 || len(types) == 0 {
			continue
		}
		point := strings.TrimSuffix(fields[4], "/")
		if (dir == point || strings.HasPrefix(dir, point+"/")) && len(point) >= len(longest) {
			longest, kind = point, types[0]
		}
	}
	if !slices.Contains(networkTypes, kind) {
		return ""
	}
	return "the spool directory is on a " + kind + " mount; locks and durable writes are only guaranteed on local disks"
}
