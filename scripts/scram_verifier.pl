#!/usr/bin/perl
# Prints the PostgreSQL SCRAM-SHA-256 verifier for the password held in the environment variable
# named by the first argument (RFC 5802 / RFC 7677, the format of pg_authid.rolpassword).
# The password is read from the environment, never from argv, and the server only ever receives
# the verifier, so it never appears in statement logs (S-11, S-16; log_statement=ddl on RDS).
# Passwords are printable ASCII (enforced by the backend settings), for which SASLprep is the
# identity, so this verifier matches the one PostgreSQL would compute.
use strict;
use warnings;
use Digest::SHA qw(hmac_sha256 sha256);
use MIME::Base64 qw(encode_base64);

my $name = shift @ARGV or die "usage: scram_verifier.pl ENV_VAR_NAME\n";
my $password = $ENV{$name};
die "$name is not set\n" unless defined $password && length $password;
die "$name must be printable ASCII\n" unless $password =~ /\A[\x20-\x7e]+\z/;

my $iterations = 4096;
open(my $random, '<:raw', '/dev/urandom') or die "cannot read /dev/urandom\n";
read($random, my $salt, 16) == 16 or die "short read from /dev/urandom\n";
close($random);

# PBKDF2-HMAC-SHA256 with one output block (32 bytes): SaltedPassword.
my $u = hmac_sha256($salt . pack('N', 1), $password);
my $salted = $u;
for (2 .. $iterations) {
    $u = hmac_sha256($u, $password);
    $salted ^= $u;
}
my $stored_key = sha256(hmac_sha256('Client Key', $salted));
my $server_key = hmac_sha256('Server Key', $salted);

printf "SCRAM-SHA-256\$%d:%s\$%s:%s\n", $iterations, encode_base64($salt, ''),
    encode_base64($stored_key, ''), encode_base64($server_key, '');
