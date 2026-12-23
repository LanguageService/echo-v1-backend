data "aws_ami" "ubuntu" {
  most_recent = true

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd/ubuntu-jammy-22.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  owners = ["099720109477"] # Canonical
}

resource "aws_security_group" "ec2_sg" {
  name        = "${var.project_name}-ec2-sg"
  description = "Security group for EC2 instance"
  vpc_id      = module.vpc.vpc_id

  ingress {
    description = "SSH"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"] # Consider restricting this to specific IPs
  }

  ingress {
    description = "HTTP"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = {
    Name        = "${var.project_name}-ec2-sg"
    Environment = var.environment
  }
}

resource "aws_instance" "app_server" {
  ami           = data.aws_ami.ubuntu.id
  instance_type = var.ec2_instance_type
  subnet_id            = module.vpc.public_subnets[0]
  vpc_security_group_ids = [aws_security_group.ec2_sg.id]
  iam_instance_profile = aws_iam_instance_profile.ec2_app_profile.name

  root_block_device {
    volume_size = 30
    volume_type = "gp3"
  }

  # User data to install docker, docker-compose, nginx, and certbot
  user_data = <<-EOF
              #!/bin/bash
              apt-get update -y
              apt-get install -y ca-certificates curl gnupg lsb-release nginx python3-certbot-nginx
              
              mkdir -p /etc/apt/keyrings
              curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
              echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null
              apt-get update -y
              apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
              usermod -aG docker ubuntu
              
              # Also install docker-compose the standalone way just in case
              curl -L "https://github.com/docker/compose/releases/download/v2.24.5/docker-compose-$(uname -s)-$(uname -m)" -o /usr/local/bin/docker-compose
              chmod +x /usr/local/bin/docker-compose

              # Configure Nginx for proxying to Docker app
              # Lets the same location serve plain HTTP and WebSocket upgrades.
              cat << 'MAP_EOF' > /etc/nginx/conf.d/websocket-upgrade.conf
              map $http_upgrade $connection_upgrade {
                  default upgrade;
                  ''      close;
              }
              MAP_EOF

              cat << 'NGINX_EOF' > /etc/nginx/sites-available/app
              server {
                  listen 80;
                  server_name backend.letusecho.com;
                  client_max_body_size 50M;

                  location / {
                      proxy_pass http://127.0.0.1:8000;
                      proxy_http_version 1.1;
                      proxy_set_header Upgrade $http_upgrade;
                      proxy_set_header Connection $connection_upgrade;
                      proxy_set_header Host $host;
                      proxy_set_header X-Real-IP $remote_addr;
                      proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
                      proxy_set_header X-Forwarded-Proto $scheme;
                      # Live translation sessions stay open up to an hour.
                      proxy_read_timeout 3600s;
                      proxy_send_timeout 3600s;
                  }
              }
              NGINX_EOF

              ln -sf /etc/nginx/sites-available/app /etc/nginx/sites-enabled/app
              rm -f /etc/nginx/sites-enabled/default
              systemctl restart nginx

              # Create setup script for Let's Encrypt
              cat << 'SCRIPT_EOF' > /usr/local/bin/setup-https.sh
              #!/bin/bash
              echo "Starting Certbot to request SSL certificate..."
              certbot --nginx -d backend.letusecho.com --non-interactive --agree-tos -m sunday@letusecho.com
              SCRIPT_EOF
              
              chmod +x /usr/local/bin/setup-https.sh
              EOF

  tags = {
    Name        = "${var.project_name}-app-server"
    Environment = var.environment
  }

  # user_data only runs on first boot. Without this, editing it makes `terraform apply`
  # stop/start (or replace) the live server. Patch running hosts with
  # nginx/enable-websockets.sh instead.
  lifecycle {
    ignore_changes = [user_data]
  }
}

resource "aws_eip" "app_server_eip" {
  instance = aws_instance.app_server.id
  domain   = "vpc"

  tags = {
    Name        = "${var.project_name}-eip"
    Environment = var.environment
  }
}

output "ec2_public_ip" {
  description = "Public IP address of the EC2 instance"
  value       = aws_instance.app_server.public_ip
}

output "ec2_instance_id" {
  description = "The ID of the EC2 instance (for SSM)"
  value       = aws_instance.app_server.id
}
