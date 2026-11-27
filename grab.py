import os
import sys
import time

import oci

DEADLINE_SECONDS = 5 * 3600 + 15 * 60  # stop before the 6h job limit; next scheduled run continues
RETRY_SECONDS = 60

config = {
    "user": os.environ["OCI_USER_OCID"],
    "key_file": os.environ["OCI_KEY_FILE"],
    "fingerprint": os.environ["OCI_FINGERPRINT"],
    "tenancy": os.environ["OCI_TENANCY_OCID"],
    "region": os.environ.get("OCI_REGION", "ap-osaka-1"),
}
compute = oci.core.ComputeClient(config)
network = oci.core.VirtualNetworkClient(config)

COMPARTMENT = os.environ["OCI_COMPARTMENT_OCID"]
AD = os.environ["OCI_AD"]
SSH_KEY = os.environ["OCI_SSH_PUBLIC_KEY"]
NAME = os.environ.get("INSTANCE_NAME", "arm-free")
VCN_NAME = "arm-vcn"
SUBNET_NAME = "arm-public-subnet"


def ensure_subnet():
    vcns = network.list_vcns(compartment_id=COMPARTMENT, display_name=VCN_NAME).data
    vcns = [v for v in vcns if v.lifecycle_state == "AVAILABLE"]
    if vcns:
        vcn = vcns[0]
    else:
        vcn = network.create_vcn(
            oci.core.models.CreateVcnDetails(
                compartment_id=COMPARTMENT, display_name=VCN_NAME, cidr_block="10.0.0.0/16"
            )
        ).data
        oci.wait_until(network, network.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")
        igw = network.create_internet_gateway(
            oci.core.models.CreateInternetGatewayDetails(
                compartment_id=COMPARTMENT,
                vcn_id=vcn.id,
                display_name="arm-igw",
                is_enabled=True,
            )
        ).data
        rt = network.get_route_table(vcn.default_route_table_id).data
        rules = list(rt.route_rules or [])
        rules.append(
            oci.core.models.RouteRule(
                destination="0.0.0.0/0",
                destination_type="CIDR_BLOCK",
                network_entity_id=igw.id,
            )
        )
        network.update_route_table(
            rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rules)
        )
    subnets = network.list_subnets(
        compartment_id=COMPARTMENT, vcn_id=vcn.id, display_name=SUBNET_NAME
    ).data
    subnets = [s for s in subnets if s.lifecycle_state == "AVAILABLE"]
    if subnets:
        return subnets[0].id
    subnet = network.create_subnet(
        oci.core.models.CreateSubnetDetails(
            compartment_id=COMPARTMENT,
            vcn_id=vcn.id,
            display_name=SUBNET_NAME,
            cidr_block="10.0.0.0/24",
            route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id],
            prohibit_public_ip_on_vnic=False,
        )
    ).data
    oci.wait_until(network, network.get_subnet(subnet.id), "lifecycle_state", "AVAILABLE")
    return subnet.id


def find_image():
    images = compute.list_images(
        compartment_id=COMPARTMENT,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape="VM.Standard.A1.Flex",
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError("No Canonical Ubuntu 24.04 image found for A1.Flex")
    return images[0].id


def existing_instance():
    resp = compute.list_instances(compartment_id=COMPARTMENT, display_name=NAME)
    alive = [i for i in resp.data if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    return alive[0] if alive else None


def launch_details(subnet_id, image_id):
    return oci.core.models.LaunchInstanceDetails(
        compartment_id=COMPARTMENT,
        display_name=NAME,
        availability_domain=AD,
        shape="VM.Standard.A1.Flex",
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=2, memory_in_gbs=12
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image", image_id=image_id, boot_volume_size_in_gbs=100
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id, assign_public_ip=True
        ),
        metadata={"ssh_authorized_keys": SSH_KEY},
    )


def main():
    subnet_id = ensure_subnet()
    image_id = find_image()
    print(f"Subnet: {subnet_id}")
    print(f"Image: {image_id}")
    start = time.time()
    attempt = 0
    while True:
        inst = existing_instance()
        if inst:
            print(f"Instance already exists: {inst.display_name} ({inst.lifecycle_state}) {inst.id}")
            return 0
        attempt += 1
        wait = RETRY_SECONDS
        try:
            resp = compute.launch_instance(launch_details(subnet_id, image_id))
            print(f"Launched on attempt {attempt}: {resp.data.display_name} {resp.data.id}")
            return 0
        except oci.exceptions.ServiceError as e:
            msg = str(e.message or "")
            code = str(e.code or "")
            print(f"Attempt {attempt} failed: {code} {msg}")
            low = (code + " " + msg).lower()
            if any(
                k in low
                for k in (
                    "notauthenticated",
                    "unauthorized",
                    "invalidsignature",
                    "signing key",
                )
            ):
                print("Auth error, stopping (check API key config).")
                return 1
            if "toomanyrequests" in low or "too many requests" in low:
                print("Rate limited, slowing down for 5 minutes.")
                wait = 300
            elif "capacity" in low:
                wait = RETRY_SECONDS
            else:
                wait = 120
        except Exception as e:
            print(f"Attempt {attempt} error: {e}")
            wait = 120
        if time.time() - start > DEADLINE_SECONDS:
            print("Deadline reached, exiting so the next scheduled run continues.")
            return 0
        time.sleep(wait)


if __name__ == "__main__":
    sys.exit(main())
