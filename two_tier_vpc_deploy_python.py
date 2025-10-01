#!/usr/bin/env python3
"""
Two-tier VPC builder that loads config from a .env file or environment variables.

Order it creates:
- VPC 10.0.0.0/16
- Public subnet 10.0.0.0/24 (map public IPs)
- Private subnet 10.0.1.0/24 (no public IPs)
- IGW + public route
- EIP + NAT in public subnet + private route
- SG allowing SSH from your MYIP_CIDR and within SG
- One public EC2 + one private EC2
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, asdict
from typing import Dict, Optional
from dotenv import load_dotenv


import boto3
from botocore.client import BaseClient


# ----------------------------- Configuration ----------------------------- #
@dataclass(frozen=True)
class Config:
    region: str
    prefix: str
    key_name: str
    myip_cidr: str
    az_suffix: str
    vpc_cidr: str = "10.0.0.0/16"
    public_cidr: str = "10.0.0.0/24"
    private_cidr: str = "10.0.1.0/24"
    project_tag: str = "kushagra-two-tier-vpc"
    owner_tag: str = "kushagra"
    env_tag: str = "lab"

    @property
    def az(self) -> str:
        return f"{self.region}{self.az_suffix}"

    @property
    def common_tags(self) -> list[dict]:
        return [
            {"Key": "Project", "Value": self.project_tag},
            {"Key": "Owner", "Value": self.owner_tag},
            {"Key": "Env", "Value": self.env_tag},
        ]


@dataclass
class Outputs:
    VpcId: str
    PublicSubnetId: str
    PrivateSubnetId: str
    InternetGatewayId: str
    ElasticIpAllocationId: str
    NatGatewayId: str
    PublicRouteTableId: str
    PrivateRouteTableId: str
    SecurityGroupId: str
    PublicInstanceId: str
    PublicInstancePublicIp: Optional[str]
    PrivateInstanceId: str
    PrivateInstancePrivateIp: Optional[str]
    AmiId: str


# ------------------------------- Logging -------------------------------- #
logging.basicConfig(format="%(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)


# ------------------------------- Clients -------------------------------- #
@dataclass(frozen=True)
class Aws:
    ec2: BaseClient
    ssm: BaseClient

    @staticmethod
    def from_region(region: str) -> "Aws":
        session = boto3.Session(region_name=region)
        return Aws(ec2=session.client("ec2"), ssm=session.client("ssm"))


# ---------------------------- Helper Functions --------------------------- #
AL2023_SSM_PARAM = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-6.1-x86_64"


def get_latest_al2023_ami(aws: Aws) -> str:
    resp = aws.ssm.get_parameters(Names=[AL2023_SSM_PARAM])
    return resp["Parameters"][0]["Value"]


def tag(aws: Aws, cfg: Config, resource_id: str, name: str) -> None:
    """Apply Name + common tags to any taggable EC2 resource ID."""
    tags = [{"Key": "Name", "Value": name}] + cfg.common_tags
    aws.ec2.create_tags(Resources=[resource_id], Tags=tags)


# --------------------------- Builders (by part) -------------------------- #
def create_vpc(aws: Aws, cfg: Config) -> str:
    vpc = aws.ec2.create_vpc(CidrBlock=cfg.vpc_cidr)["Vpc"]
    vpc_id = vpc["VpcId"]
    tag(aws, cfg, vpc_id, f"{cfg.prefix}-vpc")
    aws.ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsSupport={"Value": True})
    aws.ec2.modify_vpc_attribute(VpcId=vpc_id, EnableDnsHostnames={"Value": True})
    log.info("VPC %s created", vpc_id)
    return vpc_id


def create_subnet(aws: Aws, cfg: Config, vpc_id: str, cidr: str, az: str, name: str, map_public: bool) -> str:
    subnet = aws.ec2.create_subnet(VpcId=vpc_id, CidrBlock=cidr, AvailabilityZone=az)["Subnet"]
    subnet_id = subnet["SubnetId"]
    tag(aws, cfg, subnet_id, name)
    aws.ec2.modify_subnet_attribute(SubnetId=subnet_id, MapPublicIpOnLaunch={"Value": bool(map_public)})
    log.info("Subnet %s (%s) created", subnet_id, name)
    return subnet_id


def create_igw(aws: Aws, cfg: Config, vpc_id: str, name: str) -> str:
    igw_id = aws.ec2.create_internet_gateway()["InternetGateway"]["InternetGatewayId"]
    tag(aws, cfg, igw_id, name)
    aws.ec2.attach_internet_gateway(VpcId=vpc_id, InternetGatewayId=igw_id)
    log.info("IGW %s attached to %s", igw_id, vpc_id)
    return igw_id


def allocate_eip(aws: Aws, cfg: Config, name: str) -> str:
    alloc_id = aws.ec2.allocate_address(Domain="vpc")["AllocationId"]
    tag(aws, cfg, alloc_id, name)  # tag by AllocationId
    log.info("EIP %s allocated", alloc_id)
    return alloc_id


def create_nat_gateway_and_wait(aws: Aws, cfg: Config, subnet_id: str, alloc_id: str, name: str) -> str:
    nat = aws.ec2.create_nat_gateway(
        SubnetId=subnet_id,
        AllocationId=alloc_id,
        TagSpecifications=[{
            "ResourceType": "natgateway",
            "Tags": [{"Key": "Name", "Value": name}] + cfg.common_tags
        }],
    )
    nat_id = nat["NatGateway"]["NatGatewayId"]
    log.info("Waiting for NAT GW %s to become available...", nat_id)
    aws.ec2.get_waiter("nat_gateway_available").wait(NatGatewayIds=[nat_id])
    log.info("NAT GW %s available", nat_id)
    return nat_id


def create_public_rt(aws: Aws, cfg: Config, vpc_id: str, igw_id: str, subnet_id: str, name: str) -> str:
    rt = aws.ec2.create_route_table(VpcId=vpc_id)["RouteTable"]
    rt_id = rt["RouteTableId"]
    tag(aws, cfg, rt_id, name)
    aws.ec2.create_route(RouteTableId=rt_id, DestinationCidrBlock="0.0.0.0/0", GatewayId=igw_id)
    aws.ec2.associate_route_table(RouteTableId=rt_id, SubnetId=subnet_id)
    log.info("Public RT %s created and associated to %s", rt_id, subnet_id)
    return rt_id


def create_private_rt(aws: Aws, cfg: Config, vpc_id: str, nat_id: str, subnet_id: str, name: str) -> str:
    rt = aws.ec2.create_route_table(VpcId=vpc_id)["RouteTable"]
    rt_id = rt["RouteTableId"]
    tag(aws, cfg, rt_id, name)
    aws.ec2.create_route(RouteTableId=rt_id, DestinationCidrBlock="0.0.0.0/0", NatGatewayId=nat_id)
    aws.ec2.associate_route_table(RouteTableId=rt_id, SubnetId=subnet_id)
    log.info("Private RT %s created and associated to %s", rt_id, subnet_id)
    return rt_id


def create_security_group(aws: Aws, cfg: Config, vpc_id: str, name: str, myip_cidr: str) -> str:
    sg_id = aws.ec2.create_security_group(GroupName=name, Description=f"{name} SG", VpcId=vpc_id)["GroupId"]
    tag(aws, cfg, sg_id, name)
    # SSH from your IP
    aws.ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": myip_cidr, "Description": "SSH from my IP"}],
        }],
    )
    # SSH within the same SG (public -> private)
    aws.ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "UserIdGroupPairs": [{"GroupId": sg_id, "Description": "SSH within SG"}],
        }],
    )
    # (optional) ICMP within SG
    aws.ec2.authorize_security_group_ingress(
        GroupId=sg_id,
        IpPermissions=[{
            "IpProtocol": "icmp", "FromPort": -1, "ToPort": -1,
            "UserIdGroupPairs": [{"GroupId": sg_id, "Description": "ICMP within SG"}],
        }],
    )
    log.info("Security Group %s created", sg_id)
    return sg_id


def launch_instance(aws: Aws, cfg: Config, ami: str, key_name: str, subnet_id: str, sg_id: str, name: str) -> str:
    res = aws.ec2.run_instances(
        ImageId=ami,
        InstanceType="t3.micro",
        KeyName=key_name,
        SubnetId=subnet_id,
        SecurityGroupIds=[sg_id],
        MinCount=1,
        MaxCount=1,
        TagSpecifications=[{
            "ResourceType": "instance",
            "Tags": [{"Key": "Name", "Value": name}] + cfg.common_tags
        }],
    )
    instance_id = res["Instances"][0]["InstanceId"]
    log.info("Instance %s (%s) launching", instance_id, name)
    return instance_id


def wait_instances_running(aws: Aws, *instance_ids: str) -> None:
    aws.ec2.get_waiter("instance_running").wait(InstanceIds=list(instance_ids))
    log.info("Instances running: %s", ", ".join(instance_ids))


def describe_instance(aws: Aws, instance_id: str) -> Dict:
    return aws.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"][0]["Instances"][0]


# --------------------------------- Main --------------------------------- #
def load_config_from_env() -> Config:
    load_dotenv('.env')
    region = os.getenv("AWS_REGION")
    prefix = os.getenv("PREFIX")
    key_name = os.getenv("KEY_NAME")
    myip_cidr = os.getenv("MYIP_CIDR")
    az_suffix = os.getenv("AZ_SUFFIX")

    if not key_name:
        raise SystemExit("KEY_NAME is required (set in .env or environment).")
    if not myip_cidr:
        raise SystemExit("MYIP_CIDR is required (set in .env or environment).")

    project = os.getenv("PROJECT")
    owner = os.getenv("OWNER")
    env = os.getenv("ENV")

    return Config(
        region=region,
        prefix=prefix,
        key_name=key_name,
        myip_cidr=myip_cidr,
        az_suffix=az_suffix,
        project_tag=project,
        owner_tag=owner,
        env_tag=env,
    )


def build(cfg: Config) -> Outputs:
    aws = Aws.from_region(cfg.region)
    ami = get_latest_al2023_ami(aws)

    # Network
    vpc_id = create_vpc(aws, cfg)
    public_subnet_id = create_subnet(aws, cfg, vpc_id, cfg.public_cidr, cfg.az, f"{cfg.prefix}-public-subnet-a", True)
    private_subnet_id = create_subnet(aws, cfg, vpc_id, cfg.private_cidr, cfg.az, f"{cfg.prefix}-private-subnet-b", False)
    igw_id = create_igw(aws, cfg, vpc_id, f"{cfg.prefix}-igw")
    alloc_id = allocate_eip(aws, cfg, f"{cfg.prefix}-eip")
    nat_id = create_nat_gateway_and_wait(aws, cfg, public_subnet_id, alloc_id, f"{cfg.prefix}-nat-gw")

    # Routing
    public_rt_id = create_public_rt(aws, cfg, vpc_id, igw_id, public_subnet_id, f"{cfg.prefix}-public-rt")
    private_rt_id = create_private_rt(aws, cfg, vpc_id, nat_id, private_subnet_id, f"{cfg.prefix}-private-rt")

    # Security & Compute
    sg_id = create_security_group(aws, cfg, vpc_id, f"{cfg.prefix}-ec2-sg", cfg.myip_cidr)
    pub_id = launch_instance(aws, cfg, ami, cfg.key_name, public_subnet_id, sg_id, f"{cfg.prefix}-ec2-public")
    prv_id = launch_instance(aws, cfg, ami, cfg.key_name, private_subnet_id, sg_id, f"{cfg.prefix}-ec2-private")

    wait_instances_running(aws, pub_id, prv_id)
    pub_desc = describe_instance(aws, pub_id)
    prv_desc = describe_instance(aws, prv_id)

    return Outputs(
        VpcId=vpc_id,
        PublicSubnetId=public_subnet_id,
        PrivateSubnetId=private_subnet_id,
        InternetGatewayId=igw_id,
        ElasticIpAllocationId=alloc_id,
        NatGatewayId=nat_id,
        PublicRouteTableId=public_rt_id,
        PrivateRouteTableId=private_rt_id,
        SecurityGroupId=sg_id,
        PublicInstanceId=pub_id,
        PublicInstancePublicIp=pub_desc.get("PublicIpAddress"),
        PrivateInstanceId=prv_id,
        PrivateInstancePrivateIp=prv_desc.get("PrivateIpAddress"),
        AmiId=ami,
    )


def main() -> None:
    cfg = load_config_from_env()
    log.info("Starting build in %s with prefix=%s", cfg.region, cfg.prefix)
    outputs = build(cfg)
    print(json.dumps(asdict(outputs), indent=2))


if __name__ == "__main__":
    main()
