#!/usr/bin/env python3
"""
Teardown script for the two-tier VPC builder.

This finds resources by the Project tag (default: "kushagra-two-tier-vpc")
or the env var PROJECT and deletes them in the correct order so the VPC
can be removed.

Usage: set AWS credentials and optionally AWS_REGION and PROJECT, then run.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import List
from dotenv import load_dotenv

import boto3
from botocore.client import BaseClient

logging.basicConfig(format="%(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

def _truthy_env(value: str | None) -> bool:
    if not value:
        return False
    return value.lower() in ("1", "true", "yes", "y")

# Toggle dry-run from ENV var DRY_RUN (set to 1/true to enable)
DRY_RUN = _truthy_env(os.getenv("DRY_RUN"))


@dataclass(frozen=True)
class Config:
    region: str
    project_tag: str


@dataclass(frozen=True)
class Aws:
    ec2: BaseClient

    @staticmethod
    def from_region(region: str) -> "Aws":
        session = boto3.Session(region_name=region)
        return Aws(ec2=session.client("ec2"))


def load_config_from_env() -> Config:
    load_dotenv('.env')
    region = os.getenv("AWS_REGION")
    project = os.getenv("PROJECT")
    return Config(region=region, project_tag=project)


def find_instances(aws: Aws, project: str) -> List[str]:
    resp = aws.ec2.describe_instances(Filters=[{"Name": "tag:Project", "Values": [project]}])
    ids: List[str] = []
    for r in resp.get("Reservations", []):
        for inst in r.get("Instances", []):
            ids.append(inst["InstanceId"]) if inst.get("InstanceId") else None
    return ids


def terminate_instances(aws: Aws, instance_ids: List[str]) -> None:
    if not instance_ids:
        log.info("No instances to terminate")
        return
    log.info("Terminating instances: %s", instance_ids)
    if DRY_RUN:
        log.info("Dry-run enabled, skipping terminate_instances")
        return
    aws.ec2.terminate_instances(InstanceIds=instance_ids)
    waiter = aws.ec2.get_waiter("instance_terminated")
    waiter.wait(InstanceIds=instance_ids)
    log.info("Instances terminated")


def find_nat_gateways(aws: Aws, project: str) -> List[str]:
    resp = aws.ec2.describe_nat_gateways(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return [n["NatGatewayId"] for n in resp.get("NatGateways", [])]


def delete_nat_gateway(aws: Aws, nat_id: str, timeout: int = 600) -> None:
    log.info("Deleting NAT gateway %s", nat_id)
    if DRY_RUN:
        log.info("Dry-run enabled, skipping delete_nat_gateway %s", nat_id)
        return
    try:
        aws.ec2.delete_nat_gateway(NatGatewayId=nat_id)
    except Exception as exc:
        log.warning("delete_nat_gateway failed for %s: %s", nat_id, exc)

    # Wait until the NAT is deleted (poll)
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = aws.ec2.describe_nat_gateways(NatGatewayIds=[nat_id])
        state = resp.get("NatGateways", [{}])[0].get("State")
        log.info("NAT %s state=%s", nat_id, state)
        if state in (None, "deleted"):
            break
        time.sleep(5)
    else:
        log.warning("Timed out waiting for NAT gateway %s to be deleted", nat_id)


def find_addresses(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_addresses(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("Addresses", [])


def disassociate_and_release_address(aws: Aws, addr: dict) -> None:
    alloc_id = addr.get("AllocationId")
    assoc_id = addr.get("AssociationId")
    public_ip = addr.get("PublicIp")
    if assoc_id:
        try:
            log.info("Disassociating address %s (assoc=%s)", public_ip, assoc_id)
            if not DRY_RUN:
                aws.ec2.disassociate_address(AssociationId=assoc_id)
            else:
                log.info("Dry-run: would disassociate %s", assoc_id)
        except Exception as exc:
            log.warning("Failed to disassociate %s: %s", assoc_id, exc)
    if alloc_id:
        try:
            log.info("Releasing allocation %s", alloc_id)
            if not DRY_RUN:
                aws.ec2.release_address(AllocationId=alloc_id)
            else:
                log.info("Dry-run: would release %s", alloc_id)
        except Exception as exc:
            log.warning("Failed to release %s: %s", alloc_id, exc)


def find_route_tables(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_route_tables(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("RouteTables", [])


def delete_route_table(aws: Aws, rt: dict) -> None:
    rt_id = rt["RouteTableId"]
    # Disassociate non-main associations
    for assoc in rt.get("Associations", []):
        if assoc.get("Main"):
            continue
        assoc_id = assoc.get("RouteTableAssociationId")
        if assoc_id:
            try:
                log.info("Disassociating %s from RT %s", assoc_id, rt_id)
                if not DRY_RUN:
                    aws.ec2.disassociate_route_table(AssociationId=assoc_id)
                else:
                    log.info("Dry-run: would disassociate %s", assoc_id)
            except Exception as exc:
                log.warning("Failed to disassociate %s: %s", assoc_id, exc)
    try:
        log.info("Deleting route table %s", rt_id)
        if not DRY_RUN:
            aws.ec2.delete_route_table(RouteTableId=rt_id)
        else:
            log.info("Dry-run: would delete route table %s", rt_id)
    except Exception as exc:
        log.warning("Failed to delete route table %s: %s", rt_id, exc)


def find_internet_gateways(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_internet_gateways(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("InternetGateways", [])


def detach_and_delete_igw(aws: Aws, igw: dict) -> None:
    igw_id = igw["InternetGatewayId"]
    for att in igw.get("Attachments", []):
        vpc_id = att.get("VpcId")
        if vpc_id:
            try:
                log.info("Detaching IGW %s from VPC %s", igw_id, vpc_id)
                if not DRY_RUN:
                    aws.ec2.detach_internet_gateway(InternetGatewayId=igw_id, VpcId=vpc_id)
                else:
                    log.info("Dry-run: would detach IGW %s from VPC %s", igw_id, vpc_id)
            except Exception as exc:
                log.warning("Failed to detach IGW %s: %s", igw_id, exc)
    try:
        log.info("Deleting IGW %s", igw_id)
        if not DRY_RUN:
            aws.ec2.delete_internet_gateway(InternetGatewayId=igw_id)
        else:
            log.info("Dry-run: would delete IGW %s", igw_id)
    except Exception as exc:
        log.warning("Failed to delete IGW %s: %s", igw_id, exc)


def find_subnets(aws: Aws, project: str) -> List[str]:
    resp = aws.ec2.describe_subnets(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return [s["SubnetId"] for s in resp.get("Subnets", [])]


def delete_subnet(aws: Aws, subnet_id: str) -> None:
    try:
        log.info("Deleting subnet %s", subnet_id)
        if not DRY_RUN:
            aws.ec2.delete_subnet(SubnetId=subnet_id)
        else:
            log.info("Dry-run: would delete subnet %s", subnet_id)
    except Exception as exc:
        log.warning("Failed to delete subnet %s: %s", subnet_id, exc)


def find_security_groups(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_security_groups(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("SecurityGroups", [])


def delete_security_group(aws: Aws, sg: dict) -> None:
    sg_id = sg.get("GroupId")
    # Do not delete default SG (it cannot be deleted)
    if sg.get("GroupName") == "default":
        log.info("Skipping default SG %s", sg_id)
        return
    try:
        log.info("Deleting SG %s (%s)", sg_id, sg.get("GroupName"))
        if not DRY_RUN:
            aws.ec2.delete_security_group(GroupId=sg_id)
        else:
            log.info("Dry-run: would delete SG %s", sg_id)
    except Exception as exc:
        log.warning("Failed to delete SG %s: %s", sg_id, exc)


def find_network_interfaces(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_network_interfaces(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("NetworkInterfaces", [])


def delete_network_interface(aws: Aws, eni: dict) -> None:
    eni_id = eni.get("NetworkInterfaceId")
    attachment = eni.get("Attachment")
    if attachment and attachment.get("InstanceId"):
        try:
            log.info("Detaching ENI %s", eni_id)
            if not DRY_RUN:
                aws.ec2.detach_network_interface(AttachmentId=attachment.get("AttachmentId"), Force=True)
            else:
                log.info("Dry-run: would detach ENI %s", eni_id)
        except Exception as exc:
            log.warning("Failed to detach ENI %s: %s", eni_id, exc)
    try:
        log.info("Deleting ENI %s", eni_id)
        if not DRY_RUN:
            aws.ec2.delete_network_interface(NetworkInterfaceId=eni_id)
        else:
            log.info("Dry-run: would delete ENI %s", eni_id)
    except Exception as exc:
        log.warning("Failed to delete ENI %s: %s", eni_id, exc)


def find_vpcs(aws: Aws, project: str) -> List[dict]:
    resp = aws.ec2.describe_vpcs(Filters=[{"Name": "tag:Project", "Values": [project]}])
    return resp.get("Vpcs", [])


def delete_vpc(aws: Aws, vpc_id: str) -> None:
    try:
        log.info("Deleting VPC %s", vpc_id)
        if not DRY_RUN:
            aws.ec2.delete_vpc(VpcId=vpc_id)
        else:
            log.info("Dry-run: would delete VPC %s", vpc_id)
    except Exception as exc:
        log.warning("Failed to delete VPC %s: %s", vpc_id, exc)


def main() -> None:
    # Load config from environment variables only (PROJECT, AWS_REGION/AWS_DEFAULT_REGION)
    cfg = load_config_from_env()
    aws = Aws.from_region(cfg.region)

    log.info("Starting teardown in region %s for Project=%s (dry_run=%s)", cfg.region, cfg.project_tag, DRY_RUN)

    # 1) Terminate instances
    instances = find_instances(aws, cfg.project_tag)
    terminate_instances(aws, instances)

    # 2) Delete NAT gateways (they may block EIP release and VPC deletion)
    nat_ids = find_nat_gateways(aws, cfg.project_tag)
    for nat in nat_ids:
        delete_nat_gateway(aws, nat)

    # 3) Disassociate and release EIPs
    addrs = find_addresses(aws, cfg.project_tag)
    for a in addrs:
        disassociate_and_release_address(aws, a)

    # 4) Delete route tables (non-main)
    rts = find_route_tables(aws, cfg.project_tag)
    for rt in rts:
        delete_route_table(aws, rt)

    # 5) Detach and delete IGWs
    igws = find_internet_gateways(aws, cfg.project_tag)
    for igw in igws:
        detach_and_delete_igw(aws, igw)

    # 6) Delete subnets
    subnets = find_subnets(aws, cfg.project_tag)
    for s in subnets:
        delete_subnet(aws, s)

    # 7) Delete security groups
    sgs = find_security_groups(aws, cfg.project_tag)
    for sg in sgs:
        delete_security_group(aws, sg)

    # 8) Delete network interfaces that may be left behind
    enis = find_network_interfaces(aws, cfg.project_tag)
    for eni in enis:
        delete_network_interface(aws, eni)

    # 9) Finally delete VPCs
    vpcs = find_vpcs(aws, cfg.project_tag)
    for v in vpcs:
        delete_vpc(aws, v["VpcId"])

    log.info("Teardown completed. Check AWS console for any remaining resources.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        log.exception("Teardown failed: %s", exc)
        raise
